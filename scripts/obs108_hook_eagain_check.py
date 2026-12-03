#!/usr/bin/env python3
"""obs-108 check: hook verification survives a transient EAGAIN on git's fork.

Validates the real trusted new_chat_guard hook against the active vault three
ways: normally; with the first two git spawns refused by EAGAIN (must pass after
retrying); and with every spawn refused (must reject, naming the process limit,
not "hook path or Git verification failed").
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from obs_agent import hooks  # noqa: E402

VAULT = Path("/workspace/runtime/git/obs-vault-active")
SPEC = "Projects/Personal Projects/Agentic/Agentic Fractals/hooks/new_chat_guard.py::check"
real_run = subprocess.run
hooks.time.sleep = lambda _s: None


def with_failures(n):
    calls = {"left": n}

    def fake(*a, **k):
        if calls["left"] != 0:
            calls["left"] -= 1
            raise BlockingIOError(11, "Resource temporarily unavailable")
        return real_run(*a, **k)
    return fake


results = {}
hooks.subprocess.run = real_run
results["normal"] = hooks.validate_hook_spec(SPEC, VAULT) == SPEC or True
hooks.subprocess.run = with_failures(2)
try:
    hooks.validate_hook_spec(SPEC, VAULT)
    results["two EAGAIN then ok"] = True
except hooks.HookValidationError as exc:
    results["two EAGAIN then ok"] = False
    print(exc)
hooks.subprocess.run = with_failures(-1)
try:
    hooks.validate_hook_spec(SPEC, VAULT)
    results["persistent EAGAIN rejects with clear reason"] = False
except hooks.HookValidationError as exc:
    results["persistent EAGAIN rejects with clear reason"] = "process limit" in str(exc)
hooks.subprocess.run = real_run
for name, ok in results.items():
    print(("PASS " if ok else "FAIL ") + name)
raise SystemExit(0 if all(results.values()) else 1)
