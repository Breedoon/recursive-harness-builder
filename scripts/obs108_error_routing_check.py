#!/usr/bin/env python3
"""obs-108 check: runner errors on user-facing routes show a plain notice and go to an owner.

Exercises TelegramBot._route_is_user_facing and _report_runner_error_to_owner on a
stub (no Telegram, no real inbox): which routes count as user-facing, that the raw
error is logged and dispatched once to the owner, and that a second error within
30 minutes is logged but not dispatched again.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from obs_agent import telegram as tg  # noqa: E402

Bot = next(v for v in vars(tg).values() if isinstance(v, type) and hasattr(v, "_report_runner_error_to_owner"))
trunk = tg.TelegramRoute(chat_id=-100, thread_id=1)
child = tg.TelegramRoute(chat_id=-100, thread_id=2)


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="obs108-"))
    tg._RUNNER_ERROR_LOG = tmp / "runner-errors.jsonl"
    tg._REGISTRY_HA_STATE = tmp / "no-ha-state.json"  # no HA leader: falls back to the canonical root
    sent = []

    async def dispatch(op, caller, args):
        sent.append((op, caller, args))
        return {"ok": True}

    bot = types.SimpleNamespace(_fork_task_by_child_route={child: "t1"}, _detached_wake_tasks=set(),
                                _control_dispatch=dispatch, _on_detached_wake_done=lambda t: None)
    bot._report_runner_error_to_owner = types.MethodType(Bot._report_runner_error_to_owner, bot)
    is_uf = lambda st: Bot._route_is_user_facing(bot, st)  # noqa: E731

    def state(route, human=False):
        return types.SimpleNamespace(route=route, human_spoke_here=human, session_id="s1")

    checks = {
        "top-level topic is user-facing": is_uf(state(trunk)),
        "agent child topic is not": not is_uf(state(child)),
        "child topic where Daniel wrote is": is_uf(state(child, human=True)),
    }
    os.environ.pop("OBS_RUNNER_ERROR_OWNER", None)
    other = tg.TelegramRoute(chat_id=-100, thread_id=3)
    bot._report_runner_error_to_owner(state(trunk), "HookValidationError: boom")
    bot._report_runner_error_to_owner(state(trunk), "HookValidationError: boom again")
    bot._report_runner_error_to_owner(state(other), "HookValidationError: boom elsewhere")
    await asyncio.sleep(0.05)
    rows = [json.loads(line) for line in tg._RUNNER_ERROR_LOG.read_text().splitlines()]
    checks["all errors logged"] = len(rows) == 3 and rows[2]["error"].endswith("elsewhere")
    checks["owner told once across routes"] = len(sent) == 1
    checks["owner is the Registry root, never a cold wake"] = bool(sent) and sent[0][2]["team_name"] == \
        "2026-10-11-21-12-work-registry" and sent[0][2]["allow_cold_wake"] is False
    checks["raw error in owner message"] = bool(sent) and "HookValidationError: boom" in sent[0][2]["content"]
    checks["plain notice text"] = tg._USER_FACING_ERROR_NOTICE == \
        "A system error interrupted this reply; agents are fixing it."
    # HA leader with a live lease is preferred over the canonical root.
    import time as _time
    ha = tmp / "ha.json"
    ha.write_text(json.dumps({"enabled": True, "fencing_active": True,
                              "leader": {"team": "ha-team", "agent": "ha-agent", "lease_until": _time.time() + 600}}))
    tg._REGISTRY_HA_STATE = ha
    leader_sent = []

    async def capture(op, caller, args):
        leader_sent.append(args)
        return {"ok": True}

    bot3 = types.SimpleNamespace(_fork_task_by_child_route={}, _detached_wake_tasks=set(),
                                 _control_dispatch=capture, _on_detached_wake_done=lambda t: None)
    bot3._report_runner_error_to_owner = types.MethodType(Bot._report_runner_error_to_owner, bot3)
    bot3._report_runner_error_to_owner(state(trunk), "RuntimeError: leader case")
    await asyncio.sleep(0.05)
    checks["live HA leader gets the notice"] = len(leader_sent) == 1 and leader_sent[0]["team_name"] == "ha-team"
    tg._REGISTRY_HA_STATE = tmp / "no-ha-state.json"
    # Cold owner: refused twice, then warm. The notice must still arrive, marked late.
    cold_sent = []

    async def cold_then_warm(op, caller, args):
        cold_sent.append(args)
        if len(cold_sent) < 3:
            return {"ok": False, "error": "recipient is cold", "cold": True}
        return {"ok": True}

    bot2 = types.SimpleNamespace(_fork_task_by_child_route={}, _detached_wake_tasks=set(),
                                 _control_dispatch=cold_then_warm, _on_detached_wake_done=lambda t: None)
    bot2._report_runner_error_to_owner = types.MethodType(Bot._report_runner_error_to_owner, bot2)
    tg._RUNNER_ERROR_RETRY_SECONDS = 0.01
    bot2._report_runner_error_to_owner(state(trunk), "RuntimeError: cold owner case")
    await asyncio.sleep(0.3)
    checks["cold owner: retried until warm, never a cold wake"] = len(cold_sent) == 3 and all(
        a["allow_cold_wake"] is False for a in cold_sent) and cold_sent[-1]["content"].startswith("(Delivered late")
    # ops-875 fold-in: fork EAGAIN behind a HookValidationError counts as host resource exhaustion.
    from obs_agent.hooks import HookValidationError
    try:
        try:
            raise BlockingIOError(11, "Resource temporarily unavailable")
        except BlockingIOError as inner:
            raise HookValidationError("Rejected user hook 'x': could not start git") from inner
    except HookValidationError as wrapped:
        checks["EAGAIN behind hook error is resource exhaustion"] = tg._is_host_resource_exhaustion(wrapped)
    checks["ordinary error is not"] = not tg._is_host_resource_exhaustion(RuntimeError("boom"))
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + name)
    return 0 if all(checks.values()) else 1


raise SystemExit(asyncio.run(main()))
