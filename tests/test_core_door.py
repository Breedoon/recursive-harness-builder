from __future__ import annotations

import inspect
from pathlib import Path

from obs_agent import core_door


def test_doors_finds_only_sessions_with_a_door_and_looks_the_folder_up_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(core_door, "_projects_root", lambda _: calls.append(1) or tmp_path)
    cwd = Path("/work")
    project = tmp_path / core_door._encode_project_path(cwd)
    (project / "with" / "door").mkdir(parents=True)

    found = core_door.doors(["with", "without"] * 100, cwd)

    assert found == {"with": project / "with.jsonl"}
    assert len(calls) == 1


def test_the_poller_scans_off_the_event_loop():
    from obs_agent.telegram import TelegramBot

    source = inspect.getsource(TelegramBot._poll_background_queues_once)
    assert "asyncio.to_thread(core_door.doors" in source
