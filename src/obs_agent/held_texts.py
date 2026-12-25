"""Texts that ask Daniel for a step agents do themselves stay unsent (vault-2792).

The check itself is the vault's try_first.py. Its Stop hook refuses such a text and leaves the text's fingerprint in
`drop/`; the run goes on, and OBS must not send what was refused. A text in the same reply as a tool call is past any
hook, so OBS asks the check before it sends one. Anything unexpected sends the text.
"""
import asyncio
import hashlib
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)
STATE = Path(os.environ.get("OBS_TRY_FIRST_STATE", "/workspace/runtime/state/try-first"))
CHECK = os.environ.get("OBS_TRY_FIRST_BIN", "/workspace/runtime/bin/try-first")
WAIT_SECONDS = 25


def refused(text: str) -> bool:
    """Did the Stop hook refuse exactly this text?"""
    try:
        return bool(text.strip()) and (STATE / "drop" / hashlib.sha256(re.sub(r"\s+", "", text).encode()).hexdigest()).exists()
    except OSError:
        return False


async def may_send(text: str, *, session_id: str | None, team: str, agent: str) -> bool:
    """Ask the check about a text that came with a tool call."""
    process = None
    try:
        if not text.strip() or not os.access(CHECK, os.X_OK):
            return True
        process = await asyncio.create_subprocess_exec(
            CHECK, "outgoing", "--session", session_id or "",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "CLAUDE_CODE_TEAM_NAME": team, "CLAUDE_CODE_AGENT_NAME": agent},
        )
        await asyncio.wait_for(process.communicate(text.encode()), WAIT_SECONDS)
        return process.returncode != 3
    except Exception:
        logger.warning("[held_texts] check failed; the text is sent", exc_info=True)
        return True
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except Exception:      # it has just ended, or may not be killed: never the turn's problem
                pass
