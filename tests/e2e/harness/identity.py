"""Join native lane process evidence to post-selection build and completion records."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from uuid import UUID

BUNDLED_PATH = "/workspace/obs/.venv/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude"


def _records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _idle_checkpoints(lane_dir, rows, events, new):
    """Prove idle native process → continued file → real successful turn on the new leaf."""
    project = lane_dir / 'home/.claude/projects/-workspace-runtime-git-obs-vault-active'
    def actor(e):
        return e.get('team'), e.get('agent_name')
    for index, row in enumerate(rows):
        if row['errors'] != ['missing turn_end'] or row['requested'] != new or len(row['processes']) != 1:
            continue
        build, proc = row['session_build'], row['processes'][0]
        sid, agent = build.get('session_id'), actor(build)
        if (not sid or proc.get('resume') != sid or proc.get('ppid') != build['pid']
                or build.get('source') != 'resume' or not all(agent)):
            continue
        successor = next((r for r in rows[index+1:] if actor(r['session_build']) == agent), None)
        if not successor or successor['status'] != 'MATCH' or successor['requested'] != new:
            continue
        following = successor['session_build']
        if following.get('session_id') != sid or following['pid'] != build['pid']:
            continue
        turns = [e for e in events if e['kind'] in ('turn_start', 'turn_end')
                 and actor(e) == agent and e['ts'] < following['ts']]
        if len(turns) < 2:
            continue
        previous, start = turns[-2:]
        if (previous['kind'] != 'turn_end' or previous.get('session_id') != sid or previous.get('failed')
                or start['kind'] != 'turn_start' or not start.get('trigger_message_id')
                or start.get('pid') != build['pid'] or not previous['ts'] < build['ts'] < start['ts']):
            continue
        history = _records(project / (str(UUID(sid)) + '.jsonl'))
        transition = history[-1] if history else {}
        leaf = transition.get('in')
        if (transition.get('type') != 'obs-state' or transition.get('state') != 'continued'
                or not leaf or leaf == sid or not build['ts'] <= datetime.fromisoformat(
                    transition['timestamp'].replace('Z', '+00:00')).timestamp() < start['ts']):
            continue
        if not any(e.get('session_id') == leaf and not e.get('failed') and e.get('trigger_message_id') ==
                   start.get('trigger_message_id') for e in successor['turn_ends']):
            continue
        continuation = _records(project / (str(UUID(leaf)) + '.jsonl'))
        # OBS can follow the link before emitting turn_start. The native process
        # still resumes the predecessor, and the successor must point back to it.
        if (start.get('session_id') not in (sid, leaf) or not continuation
                or continuation[0].get('type') != 'obs-start' or continuation[0].get('session') != leaf
                or (continuation[0].get('from') or {}).get('session') != sid
                or not any(p.get('resume') == sid and p['ppid'] == build['pid'] for p in successor['processes'])):
            continue
        row.update(status='MATCH', errors=[], idle_checkpoint={'to': leaf, 'next_build': following['seq']})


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
            used_ends.add((end.get("pid"), end["seq"]))
            if (end.get("cli_path") or BUNDLED_PATH) != requested or end.get("cli_runtime") != expected_runtime:
                row["errors"].append("turn_end differs from requested CLI")
        row["status"] = "SETUP-INVALID" if row["errors"] else "MATCH"
        rows.append(row)
    # A maintenance restart can interrupt an open turn before turn_end. Count
    # its identity only when native argv0 matched and OBS records a forked
    # recovery in a different daemon followed by a fully matched resumed turn.
    for index, row in enumerate(rows):
        if row["errors"] != ["missing turn_end"]:
            continue
        build = row["session_build"]
        agent = (build.get("team"), build.get("agent_name"))
        successor = next((r for r in rows[index + 1:] if (
            r["session_build"].get("team"), r["session_build"].get("agent_name")
        ) == agent), None)
        if successor is None or successor["status"] != "MATCH":
            continue
        next_build = successor["session_build"]
        if (next_build.get("source") != "resume" or not next_build.get("pid")
                or next_build["pid"] == build.get("pid")
                or not any(not e.get("failed") for e in successor["turn_ends"])):
            continue
        recovery = next((e for e in events if e.get("kind") == "recovery"
                         and (e.get("team"), e.get("agent_name")) == agent
                         and e.get("pid") == next_build["pid"]
                         and e.get("outcome") == "forked" and e.get("source") == "run_start"
                         and e.get("old_session_id") and e.get("session_id") == next_build.get("session_id")
                         and (not build.get("session_id") or e.get("old_session_id") == build["session_id"])
                         and build["ts"] < e["ts"] <= next_build["ts"]), None)
        if recovery is not None:
            row["errors"] = []
            row["status"] = "MATCH"
            row["recovered_interruption"] = {"recovery": recovery, "next_build": next_build}
    # This fixture also exercises idle checkpoint transitions (not turns)
    # and scripted SDK processes (not agents). Neither is a session waiver.
    if manifest.get('suite') == 'core-rollout' and manifest.get('canary_cli') and not manifest.get('cli_path'):
        new = '/workspace/runtime/state/rollout/' + Path(manifest['canary_cli']).parent.name + '/obs-cli'
        _idle_checkpoints(lane_dir, rows, events, new)
        keys = ('pid', 'start', 'ppid', 'argv0')
        witnessed = {tuple(p[k] for k in keys) for p in _records(lane_dir / 'verified-probes.jsonl')}
        for proc in processes:
            if (not proc.get('team') and not proc.get('agent_name')
                    and proc['ppid'] not in {b['pid'] for b in builds}
                    and proc['argv0'] in (new, '/workspace/runtime/state/rollout/14ffe94/obs-cli')
                    and tuple(proc[k] for k in keys) in witnessed):
                used_processes.add((proc['pid'], proc['start']))
    for row in rows:
        build = row["session_build"]
        errors.extend({"agent_name": build.get("agent_name"), "build_seq": build["seq"], "reason": error}
                      for error in row["errors"])
    for process in processes:
        if (process["pid"], process["start"]) not in used_processes:
            errors.append({"reason": "CLI process has no matching session_build", "process": process})
    for end in ends:
        if (end.get("pid"), end["seq"]) not in used_ends:
            errors.append({"reason": "turn_end has no matching session_build", "turn_end": end})
    return {"lane": lane_dir.name, "requested": manifest.get("cli_path") or BUNDLED_PATH,
            "status": "SETUP-INVALID" if errors else "MATCH" if rows else "NOT-EXERCISED",
            "sessions": rows, "errors": errors}


def run_identity(run_dir: Path, manifest: dict) -> dict:
    lanes = [lane_identity(run_dir / "lanes" / lane["lane"], manifest) for lane in manifest.get("lanes", [])]
    return {"status": "SETUP-INVALID" if any(lane["errors"] for lane in lanes) else
            "MATCH" if any(lane["sessions"] for lane in lanes) else "NOT-EXERCISED", "lanes": lanes}
