"""Answer the CLI's permission questions: allow file edits under ``.claude/skills``.

OBS runs every session in ``bypassPermissions``, so the CLI only asks the
client about the safety checks bypass mode does not skip. One of them treats
any path with a ``.claude`` segment as dangerous to edit. With no
``can_use_tool`` callback the SDK fails every such question ("canUseTool
callback is not provided"), so agents could not create or edit skills or their
scripts, which the vault's agent scope gives them. This callback allows the
file-edit tools for paths that resolve under ``<vault>/.claude/skills`` and
denies every other question, which is what those questions came to before.
``.claude/settings.json``, the hooks and everything else that controls
permissions stay protected.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

_PATH_KEYS = {
    "Edit": "file_path",
    "Write": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}


def _skills_root(vault_path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(Path(vault_path) / ".claude" / "skills"))


def is_skill_edit(tool_name: str, tool_input: dict[str, Any], vault_path: str | os.PathLike[str]) -> bool:
    """True when ``tool_name`` edits one file that resolves inside the vault's skills tree."""
    key = _PATH_KEYS.get(tool_name)
    if key is None:
        return False
    raw = tool_input.get(key)
    if not isinstance(raw, str) or not raw:
        return False
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = Path(vault_path) / path
    resolved = Path(os.path.realpath(path))
    root = _skills_root(vault_path)
    return resolved != root and resolved.is_relative_to(root)


def make_can_use_tool(vault_path: str | os.PathLike[str]):
    async def can_use_tool(tool_name: str, tool_input: dict[str, Any], _context: Any):
        if is_skill_edit(tool_name, tool_input, vault_path):
            return PermissionResultAllow()
        return PermissionResultDeny(
            message=(
                f"{tool_name} needs a permission OBS does not grant: only file edits under "
                ".claude/skills are allowed past the CLI's protected-path check."
            )
        )

    return can_use_tool
