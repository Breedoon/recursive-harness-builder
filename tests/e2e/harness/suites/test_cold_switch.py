"""obs-90.9.18: a resumed conversation on the bundled CLI moves to obs-cli only at a cold turn.

Run with ``--canary-cli <obs-cli binary> --profile cold-switch --suite cold-switch`` (kill-on-idle,
so every turn builds a resumed CLI, and a 120 s Claude cache-readiness lifetime).

Two conversations are born on bundled 2.1.59 with no canary file (no record exists). The canary is
then written with ``existing_when_cold`` and percentage 100:
 - A resumes at once (warm): stays bundled, record says bundled;
 - B resumes after its last call is older than the lifetime (cold): moves to obs-cli, recalls its
   codeword, is recorded ``percentage`` on the binary, stays there on its next (warm) resume, and
   the binary's request after the move reads at least 90 percent from cache;
 - A, now cold too, moves on its next resume; percentage 0 then returns it to bundled (rollback).
Proof: ``tests/<lane>/cold-switch/proof.json``.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from datetime import datetime

import pytest

pytestmark = [pytest.mark.suite("cold-switch"), pytest.mark.needs(all_lanes=True, credential=("dev", "sub"))]

TTL = 120
RUNTIME_RE = re.compile(r"CLI runtime runtime=(\S+) reason=(.*?) model=(\S+) resume=(\S+) agent=(\S+) team=(\S+)")


class _Probe:
    def __init__(self, lane):
        self.lane = lane
        self.file = lane.lane_dir / "state" / "obs-cli-canary.json"
        self.db = lane.lane_dir / "state" / "obs-cli-runtime.sqlite3"
        self.log = lane.lane_dir / "logs" / "telegram-prod.log"
        self.canary = lane.manifest["canary_cli"]
        self.mark = 0

    def new_window(self):
        self.mark = self.log.stat().st_size if self.log.exists() else 0

    def lines(self, session_id):
        if not self.log.exists():
            return []
        with self.log.open("rb") as handle:
            handle.seek(self.mark)
            text = handle.read().decode("utf-8", "replace")
        found = [m.groups() for m in map(RUNTIME_RE.search, text.splitlines()) if m]
        return [g for g in found if g[3] == session_id]

    def write(self, **fields):
        self.file.write_text(json.dumps({"cli_path": self.canary, "agents": [], "teams": [],
                                         "new_sessions_only": True, **fields}))

    def record(self, session_id):
        if not self.db.exists():
            return None
        conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM session_runtime WHERE session_id=?", (session_id,)).fetchone()
        finally:
            conn.close()
        return dict(row) if row else None

    def idle_seconds(self, session_id):
        """Age of the transcript's last assistant record, as cache_readiness reads it."""
        path = self.lane.lane_dir / "home" / ".claude" / "projects" / "-workspace-runtime-git-obs-vault-active" / f"{session_id}.jsonl"
        stamp = None
        for line in path.read_text(encoding="utf-8").splitlines():
            if '"assistant"' in line:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") == "assistant" and row.get("timestamp"):
                    stamp = row
        assert stamp, f"no assistant record in {path}"
        return time.time() - datetime.fromisoformat(stamp["timestamp"].replace("Z", "+00:00")).timestamp(), stamp["message"].get("model")

    def usage_rows(self, session_id):
        rows = []
        path = self.lane.lane_dir / "logs" / "cache-proxy" / "usage.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("session_id") == session_id and row.get("http_status") == 200:
                    rows.append(row)
        return sorted(rows, key=lambda r: r.get("ts") or 0)


def _clis(procs):
    return [r for r in procs if r.get("args") and "--output-format" in r["args"] and r.get("state") != "Z"]


async def _wait_reaped(lane):
    """Kill-on-idle ends the CLI a couple of seconds after a turn; the next turn then builds a resumed one."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30
    while _clis(await lane.procs()):  # obs-e2e-lint: allow (process reaping emits no tap event)
        assert loop.time() < deadline, "idle route CLI was not killed within 30 s of its turn"
        await asyncio.sleep(1)  # obs-e2e-lint: allow (bounded reaping poll)


def _is_obs_cli(runtime):
    return runtime.startswith("obs-cli:")


async def test_cold_resume_moves_warm_resume_stays(lane):
    if not lane.manifest.get("canary_cli"):
        pytest.skip("run with --canary-cli <obs-cli binary>")
    if lane.profile.name != "cold-switch":
        pytest.skip("needs the cold-switch profile (kill-on-idle, 120 s cache lifetime)")
    p = _Probe(lane)
    proof: dict = {"run_id": lane.manifest["run_id"], "lane": lane.name, "canary_cli": p.canary, "ttl": TTL}
    try:
        await _scenario(lane, p, proof)
    finally:
        target = lane.run_dir / "tests" / lane.name / "cold-switch"
        target.mkdir(parents=True, exist_ok=True)
        (target / "proof.json").write_text(json.dumps(proof, indent=2, default=str) + "\n")


async def _scenario(lane, p, proof):
    nonce = uuid.uuid4().hex[:6].upper()
    assert not p.file.exists()
    convs = {}
    for name in ("A", "B"):
        topic = await lane.new_topic(f"cold-switch {name} {nonce}")
        code = f"K{name}{nonce}"
        turn = await lane.turn(topic, f"Remember the codeword {code}. Reply with exactly: NOTED-{name}-{nonce}")
        assert f"NOTED-{name}-{nonce}" in turn.text, turn.messages
        convs[name] = {"topic": topic, "code": code, "sid": turn.end["session_id"], "agent": turn.end["agent_name"]}
        assert not p.db.exists() or p.record(turn.end["session_id"]) is None, "no canary: no record"
    _, model = p.idle_seconds(convs["A"]["sid"])
    proof["model"] = model
    proof["born"] = {k: {"sid": v["sid"]} for k, v in convs.items()}

    p.write(percentage=100, models=[model], existing_when_cold=True)
    ask = "What codeword did I ask you to remember? Reply with only the codeword."

    # A: warm resume stays bundled.
    await _wait_reaped(lane)
    p.new_window()
    idle_a, _ = p.idle_seconds(convs["A"]["sid"])
    assert idle_a < TTL, f"setup: A is already cold ({idle_a:.0f}s)"
    a2 = await lane.turn(convs["A"]["topic"], ask)
    mine = p.lines(convs["A"]["sid"])
    proof["warm"] = {"idle_s": idle_a, "lines": mine, "end_cli_path": a2.end.get("cli_path"), "record": p.record(convs["A"]["sid"])}
    assert convs["A"]["code"] in a2.text, a2.messages
    assert mine and mine[-1][0].startswith("bundled-") and mine[-1][1] == "resume stays on the bundled CLI (never drawn)", mine
    assert a2.end.get("cli_path") != p.canary, a2.end
    assert proof["warm"]["record"]["cli_path"] is None, proof["warm"]

    # B: wait until its last call is older than the cache lifetime, then resume.
    while True:
        idle_b, _ = p.idle_seconds(convs["B"]["sid"])
        if idle_b > TTL + 5:
            break
        await asyncio.sleep(max(1.0, TTL + 5 - idle_b))  # obs-e2e-lint: allow (waiting out a wall-clock cache lifetime)
    await _wait_reaped(lane)
    p.new_window()
    moved_at = time.time()
    b2 = await lane.turn(convs["B"]["topic"], ask)
    mine = p.lines(convs["B"]["sid"])
    rec = p.record(convs["B"]["sid"])
    proof["cold"] = {"idle_s": idle_b, "lines": mine, "end_cli_path": b2.end.get("cli_path"), "record": rec}
    assert convs["B"]["code"] in b2.text, b2.messages  # context kept across the binary change
    assert b2.end["session_id"] == convs["B"]["sid"], b2.end
    assert mine and _is_obs_cli(mine[-1][0]) and mine[-1][1] == "resume moves to obs-cli at a cold turn", mine
    assert b2.end.get("cli_path") == p.canary, b2.end
    assert rec["assignment"] == "percentage" and rec["cli_path"] == p.canary and rec["percentage"] == 100, rec

    # B again, warm now: stays on the binary; its request after the move reads from the binary's own cache.
    await _wait_reaped(lane)
    p.new_window()
    b3 = await lane.turn(convs["B"]["topic"], f"Reply with exactly: AGAIN-{nonce}")
    mine = p.lines(convs["B"]["sid"])
    proof["sticky"] = {"lines": mine, "end_cli_path": b3.end.get("cli_path"), "record": p.record(convs["B"]["sid"])}
    assert f"AGAIN-{nonce}" in b3.text, b3.messages
    assert mine and _is_obs_cli(mine[-1][0]) and mine[-1][1].startswith("resume stays on the recorded obs-cli"), mine
    assert b3.end.get("cli_path") == p.canary, b3.end
    after = [r for r in p.usage_rows(convs["B"]["sid"]) if (r.get("ts") or 0) >= moved_at - 2]
    proof["cache_after_move"] = [{"ts": r.get("ts"), "total": r.get("total"), "cache_read": r.get("cache_read"), "cache_rate": r.get("cache_rate")} for r in after]
    assert len(after) >= 2, after
    assert all((r.get("cache_rate") or 0) >= 0.90 for r in after[1:]), proof["cache_after_move"]

    # A is cold by now: its next resume moves too (a conversation whose first resume stayed warm is not marked).
    while True:
        idle_a2, _ = p.idle_seconds(convs["A"]["sid"])
        if idle_a2 > TTL + 5:
            break
        await asyncio.sleep(max(1.0, TTL + 5 - idle_a2))  # obs-e2e-lint: allow (waiting out a wall-clock cache lifetime)
    await _wait_reaped(lane)
    p.new_window()
    a3 = await lane.turn(convs["A"]["topic"], ask)
    mine = p.lines(convs["A"]["sid"])
    proof["warm_then_cold"] = {"idle_s": idle_a2, "lines": mine, "end_cli_path": a3.end.get("cli_path"), "record": p.record(convs["A"]["sid"])}
    assert convs["A"]["code"] in a3.text, a3.messages
    assert mine and _is_obs_cli(mine[-1][0]) and mine[-1][1] == "resume moves to obs-cli at a cold turn", mine
    assert a3.end.get("cli_path") == p.canary, a3.end

    # Rollback by edit: percentage 0 returns a moved conversation to bundled at its next spawn, context kept.
    p.write(percentage=0, models=[model], existing_when_cold=True)
    await _wait_reaped(lane)
    p.new_window()
    a4 = await lane.turn(convs["A"]["topic"], ask)
    mine = p.lines(convs["A"]["sid"])
    proof["rollback"] = {"lines": mine, "end_cli_path": a4.end.get("cli_path"), "record": p.record(convs["A"]["sid"])}
    assert convs["A"]["code"] in a4.text, a4.messages
    assert mine and mine[-1][0].startswith("bundled-") and mine[-1][1] == "not selected", mine
    assert a4.end.get("cli_path") != p.canary, a4.end
    assert proof["rollback"]["record"]["cli_path"] is None, proof["rollback"]
