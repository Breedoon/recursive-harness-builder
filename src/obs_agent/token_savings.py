"""obs-145: two token savings, each with a switch that needs no release or restart.

``<state dir>/token-savings.json``::

    {"wake_full_messages": true, "shared_cache_marker": true}

Read at every use. A missing or unreadable file, or a missing key, means off.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

SWITCH_FILENAME = "token-savings.json"
SWITCH_PATH_ENV = "OBS_TOKEN_SAVINGS_PATH"


def switch_path() -> Path:
    override = os.environ.get(SWITCH_PATH_ENV, "").strip()
    if override:
        return Path(override)
    from obs_agent.cli_runtime import _state_dir

    return _state_dir() / SWITCH_FILENAME


def enabled(name: str) -> bool:
    try:
        return json.loads(switch_path().read_bytes()).get(name) is True
    except (OSError, ValueError, AttributeError):
        return False
