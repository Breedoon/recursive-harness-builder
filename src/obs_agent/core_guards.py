"""Preflight for the core's required OBS settings guard (obs-137.11).

Call ready() off the OBS event loop before a NEW core assignment. If it returns
false use today's program and alert the owner; never rewrite a conversation
already owned by the core. The core itself must enforce the guard after launch.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def ready(hooks_dir: str | Path, settings_path: str | Path, guards_program: str | Path,
          *, memory_enabled: bool = False, user_hooks: dict[str, str] | None = None,
          sdk_env: dict[str, str] | None = None, running: bool = False) -> tuple[bool, str]:
    """Check required files and supported settings before activating the fixed guard.

    Launch with OBS_CORE_GUARDS_PROGRAM and OBS_CORE_GUARDS_SETTINGS set to these
    absolute paths; when the new memory hook replaces checkpoint_hook.py also set
    OBS_CORE_MEMORY_ENABLED=1. Verify the selected binary contains the fixed guard
    separately; a successful file check is not guard-parity proof.
    """
    # These are registered by OBS today but have no corresponding core event.
    missing = {"PreCompact", "Notification", "SubagentStart", "SubagentStop"}.intersection(user_hooks or {})
    if missing:
        return False, "the core cannot run these user callbacks: " + ", ".join(sorted(missing))
    if str((sdk_env or {}).get("OBS_COMPACT_POLICY", "")).strip().lower() == "handoff":
        return False, "the core does not yet implement OBS's opt-in PreCompact handoff callback"
    hooks_dir, settings_path, guards_program = map(Path, (hooks_dir, settings_path, guards_program))
    if not hooks_dir.is_absolute() or not settings_path.is_absolute() or not guards_program.is_absolute():
        return False, "guard and settings paths must be absolute"
    if len(os.fsencode(hooks_dir / "run" / "obs-settings-guards-00000000.sock")) > 107:
        return False, "the settings guard's Unix socket path is too long"
    if shutil.which("python3") is None:
        return False, "python3 is unavailable"
    try:
        hook_list = json.loads((hooks_dir / "all.json").read_text())
        alert = hook_list.get("alert")
        if not isinstance(alert, list) or len(alert) != 4 or Path(alert[0]).name not in {"python", "python3"} or alert[1:] != ["-m", "obs_agent.core_rollout", "alert"]:
            return False, "the core alert command is missing or incorrect"
        for subdir in ("kinds", "agents"):
            folder = hooks_dir / subdir
            if folder.exists():
                for file in folder.glob("*.json"):
                    if "alert" in json.loads(file.read_text()):
                        return False, f"a hook list replaces the alert command: {file.name}"
        # Use the pinned adapter's own live-reload validator. No hook is run here.
        run = hooks_dir / 'run'
        run.mkdir(mode=0o700, exist_ok=True)
        check_settings = subprocess.run(
            ['python3', '-B', str(guards_program), '--check-settings', str(settings_path)],
            env={**os.environ, 'OBS_HOOK_SOCKET': str(run / 'preflight')},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
        )
        if running and check_settings.returncode == 3:
            hooks = json.loads(check_settings.stdout)
        elif check_settings.returncode:
            return False, 'the settings guard cannot load the current project hooks'
        else:
            hooks = json.loads(settings_path.read_text())["hooks"]
        for groups in hooks.values():
            for group in groups:
                for check in group["hooks"]:
                    command = check["command"]
                    command = re.sub(r"\$\{CLAUDE_PROJECT_DIR:-[^}]*\}", str(settings_path.parent.parent), command)
                    for script in re.findall(r'"(/[^"\n]+\.py)"', command):
                        path = Path(script)
                        if not path.is_file() or not os.access(path, os.R_OK):
                            return False, f"settings hook is missing or unreadable: {path.name}"
                        ast.parse(path.read_text(), filename=str(path))
        for file in (Path.home() / ".claude/settings.json", settings_path.with_name("settings.local.json")):
            if file.exists() and json.loads(file.read_text()).get("hooks"):
                return False, f"additional hooks in {file} are not yet supported"
        if memory_enabled and not any("checkpoint_hook.py" in h.get("command", "") for groups in hooks.values() for g in groups for h in g.get("hooks", [])):
            return False, "memory replacement is enabled but no checkpoint hook was found"
    except (OSError, ValueError, SyntaxError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        return False, f"guard preflight could not read or validate configuration: {type(exc).__name__}"
    if check_settings.returncode == 3:
        import hashlib
        return True, 'last-good:' + hashlib.sha256(json.dumps(hooks, sort_keys=True).encode()).hexdigest()
    return True, "required settings and guard files are readable; binary and end-to-end parity still require verification"
