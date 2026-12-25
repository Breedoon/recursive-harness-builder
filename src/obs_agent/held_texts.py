"""A text that asks Daniel for a step agents do themselves stays unsent once the Stop hook has refused it (vault-2792).

The check itself is the vault's try_first.py. Its Stop hook refuses the last text of a turn and leaves the text's
fingerprint in `drop/`; the agent goes on, and OBS must not send what was refused. One refusal holds back one text once:
the same words later, after a real try, go out. A text that a tool call follows is past the Stop hook, so OBS asks the
check about it before sending. Anything unexpected sends the text.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)
STATE = Path(os.environ.get("OBS_TRY_FIRST_STATE", "/workspace/runtime/state/try-first"))
CHECK = os.environ.get("OBS_TRY_FIRST_BIN", "/workspace/runtime/bin/try-first")
WAIT_SECONDS = 25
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


async def may_send(text: str, *, session_id: str, team: str, agent: str) -> bool:
    """Ask the check about a text that came with a tool call. Only its clear no (exit 3) holds the text back."""
    process = None
    try:
        if not text.strip() or not os.access(CHECK, os.X_OK):
            return True
        process = await asyncio.create_subprocess_exec(
            CHECK, "outgoing", "--session", session_id,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "CLAUDE_CODE_TEAM_NAME": team, "CLAUDE_CODE_AGENT_NAME": agent},
        )
        await asyncio.wait_for(process.communicate(text.encode("utf-8", "replace")), WAIT_SECONDS)
        return process.returncode != 3
    except Exception:
        logger.warning("[held_texts] check failed; the text is sent", exc_info=True)
        return True
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except Exception:      # it has just ended: never the turn's problem
                pass
