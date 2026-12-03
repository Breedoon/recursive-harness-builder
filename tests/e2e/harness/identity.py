"""Join native lane process evidence to post-selection build and completion records."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

BUNDLED_PATH = "/workspace/obs/.venv/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude"


def _records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _expected_restart(lane_dir: Path, build: dict, native: list[dict], events: list[dict],
                      processes: list[dict], requested: str) -> bool:
    """Exempt only one independently observed, intentionally interrupted CLI build."""
    root = lane_dir.parent.parent / "tests" / lane_dir.name
    starts = _records(root / "restart-start.jsonl")
    finishes = _records(root / "restart-finish.jsonl")
    matching = [r for r in starts if r.get("team") == build.get("team")
                and r.get("agent_name") == build.get("agent_name")
                and r.get("old_build_ts") == build.get("ts")
                and r.get("old_build_seq") == build.get("seq")
                and r.get("old_daemon_pid") == build.get("pid")]
    if len(matching) != 1:
        return False
    start = matching[0]
    done = [r for r in finishes if r.get("id") == start.get("id")]
    if len(done) != 1:
        return False
    finish = done[0]
    try:
        old_session = str(uuid.UUID(start["old_session_id"]))
        restarted_at = float(start["restart_at"])
        snapshot_at = float(finish["snapshot_at"])
        old_identity = (int(start["old_cli_pid"]), int(start["old_cli_start"]))
        new_daemon = int(finish["new_daemon_pid"])
        old_daemon = int(start["old_daemon_pid"])
        tool_id = start["tool_use_id"]
    except (KeyError, TypeError, ValueError):
        return False
    if not tool_id or not build["ts"] <= restarted_at <= snapshot_at or new_daemon == old_daemon:
        return False
    if (finish.get("restart_rc") != 0 or
            f"sent SIGUSR1 (maintenance restart) to telegram_main pid {old_daemon}" not in finish.get("restart_stdout", "")):
        return False
    if not any((p.get("pid"), p.get("start")) == old_identity and p.get("argv0") == requested
               and p.get("ts", 0) <= restarted_at for p in native):
        return False
    snapshot = finish.get("after_processes")
    if not isinstance(snapshot, list) or any(not isinstance(p, dict) or
                                             ((p.get("pid"), p.get("start")) == old_identity
                                              and p.get("state") not in {"Z", "X"}) for p in snapshot):
        return False
    if not any(p.get("pid") == new_daemon and p.get("state") not in {"Z", "X"} for p in snapshot):
        return False
    session_path = lane_dir / "home" / ".claude" / "projects" / "-workspace-runtime-git-obs-vault-active" / (old_session + ".jsonl")
    try:
        old_rows = _records(session_path)
    except (OSError, ValueError):
        return False
    if not any(block.get("type") == "tool_use" and block.get("name") == "Bash" and block.get("id") == tool_id
               for row in old_rows if isinstance(row, dict) and row.get("type") == "assistant"
               and row.get("sessionId") == old_session and isinstance(row.get("message"), dict)
               for block in (row["message"].get("content") or []) if isinstance(block, dict)):
        return False
    team, agent = build.get("team"), build.get("agent_name")
    resumed = [e for e in events if e.get("kind") == "session_build" and e.get("team") == team
               and e.get("agent_name") == agent and e.get("pid") == new_daemon
               and e.get("source") == "resume" and e.get("ts", 0) >= restarted_at and e.get("session_id")]
    for later in resumed:
        new_session = later["session_id"]
        linked = new_session == old_session or any(
            e.get("kind") == "recovery" and e.get("team") == team and e.get("agent_name") == agent
            and e.get("outcome") == "forked" and e.get("old_session_id") == old_session
            and e.get("session_id") == new_session and restarted_at <= e.get("ts", 0) <= later["ts"]
            for e in events)
        next_builds = [e["ts"] for e in resumed if e["ts"] > later["ts"]]
        until = min(next_builds) if next_builds else float("inf")
        native_resume = any(p.get("team") == team and p.get("agent_name") == agent
                            and p.get("argv0") == requested and later["ts"] <= p.get("ts", 0) < until
                            for p in processes)
        completed = any(e.get("kind") == "turn_end" and e.get("team") == team and e.get("agent_name") == agent
                        and e.get("pid") == new_daemon and e.get("session_id") == new_session
                        and e.get("failed") is False and later["ts"] <= e.get("ts", 0) < until
                        for e in events)
        if linked and native_resume and completed:
            return True
    return False


# Bounds for _session_continued_after_restart_wake, from the observed restart protocol:
# - The restart witness (restart_identity.before_restart) is recorded while its own turn is held in
#   a tool call; obs22 holds it in `sleep 25`, and _expected_restart requires that tool call to be
#   cut off by the restart. So the witness window, from the witness's build to the restart, lasts
#   at most the tool plus model start-up. Observed 3.9 s (run 20261203T161000Z-855abc); 60 s allows
#   for slow model start-up without admitting a long-running or hung wake.
# - The same session must be continued by the new daemon within 15 minutes of the restart, OBS's
#   maintenance recovery window (Host Maintenance, "Restarting OBS without losing running agents");
#   a later build is not counted as this restart's continuation. Observed 36.9 s.
_WITNESS_WINDOW_MAX_S = 60.0
_SESSION_CONTINUATION_MAX_S = 900.0


def _session_continued_after_restart_wake(lane_dir: Path, build: dict, native: list[dict],
                                          events: list[dict], processes: list[dict], requested: str) -> bool:
    """A turn OBS started by itself (trigger ``none``) inside a recorded restart witness's window and
    cut off by that restart, whose session the new daemon then continued and completed a turn on.

    This proves session continuation after the restart, not that the interrupted wake itself was
    recovered: in run 20261203T161000Z-855abc the child's idle notice woke its parent (trigger none)
    0.1 s after the witness's held turn began and 3.8 s before the restart, so that build had no
    turn_end under the old daemon; the parent's first build under the new daemon was a
    message-triggered turn on the same session (OBS's own "maintenance restart: resuming the turn
    that was cut off" notice), which completed. The rule does not check that the wake's work was
    carried out. Test-driven turns (message-triggered, the witness included) never qualify: they
    must pass ``_expected_restart``. Required here, all from independent records:
    - the wake's own turn_start under the build's daemon, with trigger ``none``;
    - a successful recorded restart of exactly that daemon whose witness is in the same team, with
      the wake's build and every CLI of it started inside the witness window (witness build to
      restart), and that window no longer than _WITNESS_WINDOW_MAX_S;
    - this build's CLIs recorded with the requested argv0 and all gone in the post-restart snapshot;
    - the agent's first build under the new daemon after the restart is a ``resume`` build, within
      _SESSION_CONTINUATION_MAX_S, of the same session (or its recorded fork), with its own CLI and
      only unfailed turn_ends on that session before the agent's next build (at least one).
    """
    team, agent = build.get("team"), build.get("agent_name")
    wake = [e for e in events if e.get("kind") == "turn_start" and e.get("team") == team
            and e.get("agent_name") == agent and e.get("pid") == build.get("pid")
            and build["ts"] - 2 <= e.get("ts", 0) <= build["ts"]]
    if len(wake) != 1 or wake[0].get("trigger") != "none":
        return False
    if not native or any(p.get("argv0") != requested for p in native):
        return False
    old_session = build.get("session_id")
    if not old_session:
        return False
    identities = {(p.get("pid"), p.get("start")) for p in native}
    root = lane_dir.parent.parent / "tests" / lane_dir.name
    finishes = _records(root / "restart-finish.jsonl")
    for start in _records(root / "restart-start.jsonl"):
        done = [r for r in finishes if r.get("id") == start.get("id")]
        if len(done) != 1 or start.get("team") != team:
            continue
        finish = done[0]
        try:
            old_daemon = int(start["old_daemon_pid"])
            witness_built = float(start["old_build_ts"])
            restarted_at = float(start["restart_at"])
            new_daemon = int(finish["new_daemon_pid"])
        except (KeyError, TypeError, ValueError):
            continue
        if build.get("pid") != old_daemon or new_daemon == old_daemon:
            continue
        if not 0 <= restarted_at - witness_built <= _WITNESS_WINDOW_MAX_S:
            continue
        if not witness_built <= build["ts"] <= restarted_at:
            continue
        if any(not build["ts"] <= p.get("ts", 0) <= restarted_at for p in native):
            continue
        if (finish.get("restart_rc") != 0 or
                f"sent SIGUSR1 (maintenance restart) to telegram_main pid {old_daemon}" not in finish.get("restart_stdout", "")):
            continue
        snapshot = finish.get("after_processes")
        if not isinstance(snapshot, list) or any(
                not isinstance(p, dict) or ((p.get("pid"), p.get("start")) in identities and p.get("state") not in {"Z", "X"})
                for p in snapshot):
            continue
        after = sorted((e for e in events if e.get("kind") == "session_build" and e.get("team") == team
                        and e.get("agent_name") == agent and e.get("ts", 0) >= restarted_at),
                       key=lambda e: e.get("ts", 0))
        if not after:
            continue
        later = after[0]
        if (later.get("pid") != new_daemon or later.get("source") != "resume" or not later.get("session_id")
                or later["ts"] - restarted_at > _SESSION_CONTINUATION_MAX_S):
            continue
        new_session = later["session_id"]
        linked = new_session == old_session or any(
            e.get("kind") == "recovery" and e.get("team") == team and e.get("agent_name") == agent
            and e.get("outcome") == "forked" and e.get("old_session_id") == old_session
            and e.get("session_id") == new_session and restarted_at <= e.get("ts", 0) <= later["ts"]
            for e in events)
        until = after[1]["ts"] if len(after) > 1 else float("inf")
        native_resume = any(p.get("team") == team and p.get("agent_name") == agent
                            and p.get("argv0") == requested and later["ts"] <= p.get("ts", 0) < until
                            for p in processes)
        ends = [e for e in events if e.get("kind") == "turn_end" and e.get("team") == team
                and e.get("agent_name") == agent and e.get("pid") == new_daemon
                and later["ts"] <= e.get("ts", 0) < until]
        completed = bool(ends) and all(e.get("failed") is False and e.get("session_id") == new_session for e in ends)
        if linked and native_resume and completed:
            return True
    return False


def lane_identity(lane_dir: Path, manifest: dict) -> dict:
    """Missing or incoherent execution proof is setup-invalid, never a binary test result."""
    events = _records(lane_dir / "events.jsonl")
    processes = _records(lane_dir / "cli-processes.jsonl")
    builds = [e for e in events if e.get("kind") == "session_build"]
    # A test that deliberately deletes an agent's topic records it here: a session started
    # at or after that moment can never complete, so its missing completion is expected.
    teardown = _records(lane_dir.parent.parent / "tests" / lane_dir.name / "expected-teardown.jsonl")
    torn_down = {(t.get("team"), t.get("agent_name")): float(t["deleted_at"]) for t in teardown}
    ends = [e for e in events if e.get("kind") == "turn_end"]
    rows, errors = [], []
    used_processes, used_ends = set(), set()
    for index, build in enumerate(builds):
        agent = (build.get("team"), build.get("agent_name"))
        later = [e["ts"] for e in builds[index + 1:]
                 if (e.get("team"), e.get("agent_name")) == agent]
        until = min(later) if later else float("inf")
        native = [p for p in processes if (p.get("team"), p.get("agent_name")) == agent
                  and build["ts"] <= p["ts"] < until]
        completions = [e for e in ends if (e.get("team"), e.get("agent_name")) == agent
                       and build["ts"] <= e["ts"] < until]
        # --canary-cli suites deliberately vary the requested runtime by fixture.
        # An explicit --cli-path is never relaxed by what the runtime happened to report.
        requested = manifest.get("cli_path") or (
            build.get("cli_path") if manifest.get("canary_cli") else None) or BUNDLED_PATH
        expected_runtime = "cc-2.1.59" if requested == BUNDLED_PATH else "cli:" + Path(requested).name
        row = {"requested": requested, "session_build": build, "processes": native,
               "turn_ends": completions, "errors": []}
        expected_dead = agent in torn_down and build["ts"] >= torn_down[agent] - 5 and not completions
        if expected_dead:
            row["expected_teardown"] = True
        if not native and not expected_dead:
            row["errors"].append("missing independent CLI argv0")
        if not completions and not expected_dead:
            if _expected_restart(lane_dir, build, native, events, processes, requested):
                row["expected_restart"] = True
            elif _session_continued_after_restart_wake(lane_dir, build, native, events, processes, requested):
                row["session_continued_after_restart"] = True
            else:
                row["errors"].append("missing turn_end")
        actual_build = build.get("cli_path") or BUNDLED_PATH
        expected_build = "cc-2.1.59" if requested == BUNDLED_PATH else "cli-path"
        if actual_build != requested or build.get("runtime") != expected_build:
            row["errors"].append("session_build differs from requested CLI")
        if requested == BUNDLED_PATH and build.get("version") != "2.1.59":
            row["errors"].append("bundled version is not pinned 2.1.59")
        for process in native:
            used_processes.add((process["pid"], process["start"]))
            if process.get("argv0") != requested:
                row["errors"].append("native process argv0 differs from requested CLI")
        for end in completions:
            used_ends.add(id(end))
            if (end.get("cli_path") or BUNDLED_PATH) != requested or end.get("cli_runtime") != expected_runtime:
                row["errors"].append("turn_end differs from requested CLI")
        row["status"] = "SETUP-INVALID" if row["errors"] else "MATCH"
        rows.append(row)
        errors.extend({"agent_name": agent[1], "build_seq": build["seq"], "reason": error}
                      for error in row["errors"])
    for process in processes:
        if (process["pid"], process["start"]) not in used_processes:
            errors.append({"reason": "CLI process has no matching session_build", "process": process})
    for end in ends:
        if id(end) not in used_ends:
            errors.append({"reason": "turn_end has no matching session_build", "turn_end": end})
    return {"lane": lane_dir.name, "requested": manifest.get("cli_path") or BUNDLED_PATH,
            "status": "SETUP-INVALID" if errors else "MATCH" if rows else "NOT-EXERCISED",
            "sessions": rows, "errors": errors}


def run_identity(run_dir: Path, manifest: dict) -> dict:
    lanes = [lane_identity(run_dir / "lanes" / lane["lane"], manifest) for lane in manifest.get("lanes", [])]
    return {"status": "SETUP-INVALID" if any(lane["errors"] for lane in lanes) else
            "MATCH" if any(lane["sessions"] for lane in lanes) else "NOT-EXERCISED", "lanes": lanes}
