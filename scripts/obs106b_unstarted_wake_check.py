#!/usr/bin/env python3
"""obs-106 follow-up check: a child a restart cut off before its first turn keeps
its launch request when a message wakes it.

Calls TelegramBot._unstarted_child_launch_prompt on a stub holding one restored
record (the state obs-105's restore leaves it in), then the same record in the
states that must NOT get the launch request.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from obs_agent import telegram as tg  # noqa: E402

TelegramBot = next(v for v in vars(tg).values()
                   if isinstance(v, type) and hasattr(v, "_unstarted_child_launch_prompt"))
route = tg.TelegramRoute(chat_id=-100, thread_id=7)


def record(**kw):
    base = dict(task_id="t1", parent_route=tg.TelegramRoute(chat_id=-100, thread_id=1),
                parent_session_id_at_launch="p", parent_source_uuid="u", child_route=route,
                child_session_id="", prompt="Find two pairs of raczki.", status="failed",
                error=tg._RESTART_INTERRUPTED_ERROR)
    base.update(kw)
    return tg._ForkTaskRecord(**base)


def stub(rec, resumable=False):
    obj = types.SimpleNamespace(
        _fork_tasks_by_id={rec.task_id: rec}, _fork_task_by_child_route={route: rec.task_id},
        _session_resumable=lambda sid: resumable,
    )
    obj._compose_prompt_file_context = TelegramBot._compose_prompt_file_context  # staticmethod
    return obj


def call(rec, *, session_id=None, resumable=False):
    state = types.SimpleNamespace(route=route, session_id=session_id)
    return TelegramBot._unstarted_child_launch_prompt(stub(rec, resumable), state)


checks = {
    "unstarted, no session -> launch request": bool((call(record()) or "").endswith("Find two pairs of raczki.")),
    "session with transcript -> none": call(record(), session_id="s1", resumable=True) is None,
    "session id but no transcript -> launch request": call(record(), session_id="s1", resumable=False) is not None,
    "not restart-interrupted -> none": call(record(error=None, status="completed")) is None,
    "other failure -> none": call(record(error="boom")) is None,
}
for name, ok in checks.items():
    print(("PASS " if ok else "FAIL ") + name)
raise SystemExit(0 if all(checks.values()) else 1)
