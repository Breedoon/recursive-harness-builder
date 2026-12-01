"""Isolated OBS lane plus synthetic Dot/ACP adapter journeys.

The simulator is not the real Dot, the real ACP provider, or native OBS inbox
routing. It exercises candidate components inside an isolated lane process.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.suite("external-agent-simulator"), pytest.mark.needs(all_lanes=True)]


async def run_phase(lane, root: Path, phase: str, *, intervene: bool = False) -> dict:
    code_dir = Path(lane.info["code_dir"])
    script = code_dir / "tests/e2e/harness/external_agent_simulator.py"
    command = ["/workspace/obs/.venv/bin/python", str(script), phase, "--root", str(root)]
    if intervene:
        command.append("--intervene")
    result = await lane.exec(*command, env={"PYTHONPATH": str(code_dir / "src")}, cwd=str(code_dir), timeout=90)
    assert result["rc"] == 0, {"phase": phase, "rc": result["rc"], "stderr": result["stderr"][-2000:]}
    return json.loads(result["stdout"])


async def test_userbot_lane_and_synthetic_provider_journeys(lane):
    topic = await lane.new_topic("external-agent simulator")
    nonce = uuid.uuid4().hex[:8].upper()
    native = await lane.turn(topic, f"Reply with exactly: SIMULATOR-READY-{nonce}")
    assert native.end.get("failed") is False
    assert f"SIMULATOR-READY-{nonce}" in native.text

    root = lane.lane_dir / ("external-agent-sim-" + uuid.uuid4().hex)
    first = await run_phase(lane, root, "start")
    assert first == {"phase": "start", "state": "accepted", "send_count": 1}
    resumed = await run_phase(lane, root, "resume")
    assert resumed == {"phase": "resume", "state": "simulated-inbox-delivered",
                       "second_team_queued_then_sent": True, "real_obs_inbox_used": False,
                       "real_dot_used": False}

    interrupted_root = lane.lane_dir / ("external-agent-intervention-" + uuid.uuid4().hex)
    await run_phase(lane, interrupted_root, "start", intervene=True)
    interrupted = await run_phase(lane, interrupted_root, "resume")
    assert interrupted == {"phase": "resume", "state": "intervention-quarantined", "reply_delivered": False}

    acp_root = lane.lane_dir / ("external-agent-acp-" + uuid.uuid4().hex)
    acp = await run_phase(lane, acp_root, "acp")
    assert acp == {"phase": "acp", "state": "simulated-permission-complete", "real_acp_used": False}
