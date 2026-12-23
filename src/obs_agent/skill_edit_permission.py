"""Answer the CLI's permission questions: allow file edits under ``.claude/skills``.

OBS runs every session in ``bypassPermissions``, so the CLI only asks the
client about the safety checks bypass mode does not skip. One of them treats
any path with a ``.claude`` segment as dangerous to edit. With no
``can_use_tool`` callback the SDK fails every such question ("canUseTool
callback is not provided"), so agents could not create or edit skills or their
scripts, which the vault's agent scope gives them. This callback allows the
file-edit tools for paths that resolve under ``<vault>/.claude/skills`` and
denies every other question, which is what those questions came to before.
``<vault>/.claude/settings.json`` may be edited when the result is valid JSON
and keeps every hook it had (the trunk, 23 December 10:21Z: hook lines went in
this way before obs-cli). The hook scripts and everything else that controls
permissions stay protected.
"""

from __future__ import annotations

import json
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
# Names the CLI protects anywhere; they stay protected inside skills too.
_PROTECTED_DIRS = {".git", ".claude", ".vscode", ".idea"}
_PROTECTED_FILES = {
    ".gitconfig", ".gitmodules", ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".profile",
    ".ripgreprc", ".mcp.json", ".claude.json", "settings.json", "settings.local.json",
}


def _skills_root(vault_path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(Path(vault_path) / ".claude" / "skills"))


def is_skill_edit(tool_name: str, tool_input: dict[str, Any], vault_path: str | os.PathLike[str]) -> bool:
    """True when ``tool_name`` edits one file that resolves inside the vault's skills tree."""
    key = _PATH_KEYS.get(tool_name)
    if key is None:
        return False
    raw = tool_input.get(key)
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return False
    if raw.startswith("~") and not raw.startswith("~/"):
        return False  # obs-cli reads ~user/... as relative to its cwd
    expanded = os.path.expanduser(raw)
    # Relative paths resolve against the CLI's current directory, which may
    # not be the vault after a cd, so only absolute paths are judged.
    if not os.path.isabs(expanded):
        return False
    root = _skills_root(vault_path)
    # The CLI folds ".." before following symlinks for Write/Edit, and not for
    # NotebookEdit; both readings must land inside the skills tree.
    for candidate in (expanded, os.path.normpath(expanded)):
        resolved = Path(os.path.realpath(candidate))
        if resolved == root or not resolved.is_relative_to(root):
            return False
        parts = resolved.relative_to(root).parts
        if any(p.lower() in _PROTECTED_DIRS for p in parts[:-1]) or parts[-1].lower() in _PROTECTED_FILES:
            return False
    return True


def _is_settings_path(tool_name: str, tool_input: dict[str, Any], vault_path: str | os.PathLike[str]) -> bool:
    if tool_name not in ("Edit", "Write", "MultiEdit"):
        return False
    raw = tool_input.get("file_path")
    if not isinstance(raw, str) or not raw or raw != raw.strip() or not os.path.isabs(raw):
        return False
    target = os.path.realpath(Path(vault_path) / ".claude" / "settings.json")
    return all(os.path.realpath(c) == target for c in (raw, os.path.normpath(raw)))


def _apply_edit(text: str, old: Any, new: Any, replace_all: bool) -> str:
    if not isinstance(old, str) or not isinstance(new, str) or not old:
        raise ValueError("an edit needs old_string and new_string")
    if not new:
        # The CLI also swallows a following newline when new_string is empty
        # (review B2); hooks are only ever added, so an empty one is refused.
        raise ValueError("new_string may not be empty in settings.json")
    count = text.count(old)
    if count == 0 or (count > 1 and not replace_all):
        raise ValueError("old_string must match exactly once (or set replace_all)")
    return text.replace(old, new) if replace_all else text.replace(old, new, 1)


def _hooks(settings: Any) -> set[tuple[str, str, str]]:
    """Every (event, matcher, command) the settings file installs."""
    found: set[tuple[str, str, str]] = set()
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            matcher = str(group.get("matcher", ""))
            for hook in group.get("hooks") or []:
                if isinstance(hook, dict):
                    found.add((str(event), matcher, json.dumps(hook, sort_keys=True)))
    return found


def check_settings_edit(tool_name: str, tool_input: dict[str, Any], vault_path: str | os.PathLike[str]) -> str | None:
    """Why an edit of ``.claude/settings.json`` must be refused, or None to allow it.

    One bad edit there reaches every conversation, so the result must parse as
    JSON and keep every hook that was installed (adding hooks is fine).
    """
    path = Path(vault_path) / ".claude" / "settings.json"
    try:
        current = path.read_text(encoding="utf-8")
        before = json.loads(current)
    except (OSError, ValueError) as exc:
        return f"the current settings.json could not be read as JSON ({type(exc).__name__})"
    try:
        if tool_name == "Write":
            after_text = tool_input.get("content")
            if not isinstance(after_text, str):
                return "Write needs content"
        elif tool_name == "Edit":
            after_text = _apply_edit(current, tool_input.get("old_string"), tool_input.get("new_string"),
                                     bool(tool_input.get("replace_all")))
        else:
            after_text = current
            for edit in tool_input.get("edits") or []:
                after_text = _apply_edit(after_text, edit.get("old_string"), edit.get("new_string"),
                                         bool(edit.get("replace_all")))
    except ValueError as exc:
        return str(exc)
    try:
        after = json.loads(after_text, parse_constant=_reject_constant)
    except ValueError as exc:
        return f"the edited settings.json would not be valid JSON ({exc})"
    if not isinstance(after, dict) or not isinstance(before, dict):
        return "settings.json must stay a JSON object"
    # Only hooks may be added; every other setting (disableAllHooks, model,
    # permissions, env, ...) stays exactly as it is (review B1).
    if {k: v for k, v in after.items() if k != "hooks"} != {k: v for k, v in before.items() if k != "hooks"}:
        return "only hooks may be added; every other setting must stay as it is"
    malformed = _malformed_hooks(after.get("hooks", {}))
    if malformed:
        return malformed
    lost = _hooks(before) - _hooks(after)
    if lost:
        names = sorted({f"{event} {matcher or '*'}" for event, matcher, _ in lost})
        return "the edit would remove or change existing hooks (" + ", ".join(names) + "); hooks may only be added"
    return None


_HOOK_EVENTS = {"PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SubagentStop", "Notification",
                "PreCompact", "SessionStart", "SessionEnd"}


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _malformed_hooks(hooks: Any) -> str | None:
    """Why the hooks block is not one the CLI runs as written, or None."""
    if not isinstance(hooks, dict):
        return "hooks must be an object"
    for event, groups in hooks.items():
        if event not in _HOOK_EVENTS:
            return f"unknown hook event {event!r}"
        if not isinstance(groups, list):
            return f"hooks.{event} must be a list"
        for group in groups:
            if not isinstance(group, dict) or set(group) - {"matcher", "hooks"}:
                return f"a hooks.{event} entry must hold only matcher and hooks"
            if "matcher" in group and not isinstance(group["matcher"], str):
                return f"a hooks.{event} matcher must be text"
            entries = group.get("hooks")
            if not isinstance(entries, list) or not entries:
                return f"a hooks.{event} entry needs a non-empty hooks list"
            for hook in entries:
                if (not isinstance(hook, dict) or hook.get("type") != "command"
                        or not isinstance(hook.get("command"), str) or not hook["command"].strip()
                        or set(hook) - {"type", "command", "timeout"}
                        or ("timeout" in hook and (isinstance(hook["timeout"], bool)
                                                   or not isinstance(hook["timeout"], (int, float))
                                                   or not 0 < hook["timeout"] <= 86400))):
                    return f"a hooks.{event} hook must be {{type: command, command, optional 0 < timeout <= 86400}}"
    return None


def make_can_use_tool(vault_path: str | os.PathLike[str]):
    async def can_use_tool(tool_name: str, tool_input: dict[str, Any], _context: Any):
        if is_skill_edit(tool_name, tool_input, vault_path):
            return PermissionResultAllow()
        if _is_settings_path(tool_name, tool_input, vault_path):
            reason = check_settings_edit(tool_name, tool_input, vault_path)
            if reason is None:
                return PermissionResultAllow()
            return PermissionResultDeny(message=f"settings.json edit refused: {reason}.")
        return PermissionResultDeny(
            message=(
                f"{tool_name} needs a permission OBS does not grant: only file edits under "
                ".claude/skills are allowed past the CLI's protected-path check."
            )
        )

    return can_use_tool
