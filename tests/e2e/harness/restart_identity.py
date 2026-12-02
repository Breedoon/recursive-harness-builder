"""Capture precise test-owned evidence for an intentionally interrupted CLI."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()


async def before_restart(lane, *, team: str, agent: str, session_id: str, tool_use_id: str) -> dict:
    """Record one live CLI and a concrete persisted tool call before a lane restart."""
    uuid.UUID(session_id)
    assert team and agent and tool_use_id
    builds = [e for e in lane.find("session_build", agent=agent) if e.get("team") == team]
    assert builds, "no native session_build for the intended interrupted agent"
    build = builds[-1]
    running = {(p["pid"], p["start"]) for p in await lane.procs() if p.get("state") not in {"Z", "X"}}
    process_file = lane.lane_dir / "cli-processes.jsonl"
    processes = [json.loads(line) for line in process_file.read_text().splitlines() if line.strip()]
    candidates = [p for p in processes if p.get("team") == team and p.get("agent_name") == agent
                  and p.get("ts", 0) >= build["ts"] and (p["pid"], p["start"]) in running]
    assert len(candidates) == 1, {"live_cli_count": len(candidates), "agent": agent}
    daemon = await lane.ready()
    assert daemon.get("obs_pid") == build.get("pid"), "session_build and current daemon differ"
    record = {"id": uuid.uuid4().hex, "team": team, "agent_name": agent, "old_session_id": session_id,
              "tool_use_id": tool_use_id, "old_build_ts": build["ts"], "old_build_seq": build["seq"],
              "old_daemon_pid": build["pid"], "old_cli_pid": candidates[0]["pid"],
              "old_cli_start": candidates[0]["start"], "restart_at": time.time()}
    _append(lane.run_dir / "tests" / lane.name / "restart-start.jsonl", record)
    return record


async def after_restart(lane, before: dict, restarted: dict) -> None:
    """Record the actual new daemon and a lane-local post-restart process snapshot."""
    assert restarted["restart"].get("rc") == 0, restarted
    assert f"sent SIGUSR1 (maintenance restart) to telegram_main pid {before['old_daemon_pid']}" in restarted["restart"].get("stdout", ""), restarted
    new_daemon = restarted["ready"].get("obs_pid")
    assert new_daemon and new_daemon != before["old_daemon_pid"], restarted
    processes = [{"pid": p["pid"], "start": p["start"], "state": p["state"]} for p in await lane.procs()]
    assert not any(p["pid"] == before["old_cli_pid"] and p["start"] == before["old_cli_start"]
                   and p["state"] not in {"Z", "X"} for p in processes), "old CLI survived restart"
    _append(lane.run_dir / "tests" / lane.name / "restart-finish.jsonl",
            {"id": before["id"], "new_daemon_pid": new_daemon, "snapshot_at": time.time(),
             "restart_rc": restarted["restart"]["rc"], "restart_stdout": restarted["restart"].get("stdout", ""),
             "after_processes": processes})
