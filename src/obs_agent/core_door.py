"""What the new core's agents have at their door (obs-137).

Its conversation file begins with an ``obs-start`` row, and ``SESSION/door/`` next to it holds what
others left for it. A message left there for a resting agent of OBS waits for OBS to start a turn:
the core takes it along with that turn.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from obs_agent.context_jsonl import _encode_project_path, _projects_root

WAKE_TEXT = "(System: what was left at your door follows.)"


def is_core_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.readline(65536).startswith(b'{"type":"obs-start"')
    except OSError:
        return False


def doors(session_ids: list[str], cwd: Path) -> dict[str, Path]:
    """The conversation files of those sessions for which something was ever left. One look each, no
    search: OBS asks this for every agent it has, every few seconds, off its event loop."""
    folder = _projects_root(None) / _encode_project_path(cwd)
    base = str(folder)
    return {
        session: folder / f"{session}.jsonl"
        for session in session_ids
        if os.path.isdir(f"{base}/{session}/door")
    }


def waiting(path: Path) -> frozenset[str]:
    """The names of what was left there that is a reason to start the agent of this conversation."""
    names = set()
    try:
        files = list((path.with_suffix("") / "door").iterdir())
    except OSError:
        return frozenset()
    for file in files:
        if file.suffix != ".json":
            continue
        try:
            left = json.loads(file.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(left, dict) and left.get("do") in ("send", "continue") and not left.get("later"):
            names.add(file.name)
    return frozenset(names)
