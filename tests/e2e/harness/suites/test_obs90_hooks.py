"""obs-90.9.4 comparison probe: the same hook calls under the stock CLI and a candidate CLI.

Scratch test (not for upstream as is). Two probes:
- command hooks from the lane vault's settings.json: a recorder appends each hook's stdin payload to
  lane state, so the runs can be compared event by event and key by key;
- an OBS SDK callback hook (AgentTask ``hooks=``) that records its input and denies one Bash command,
  so the deny must reach the model as a refused tool call.
"""
from __future__ import annotations

import json
import subprocess
import uuid

import pytest

from tests.e2e.harness.suites.test_obs22_agent_shapes import _launch
from tests.e2e.harness.suites.test_inc11_stability import _jsonl_rows

pytestmark = [pytest.mark.suite("obs90cmp"), pytest.mark.needs(all_lanes=False, credential=("dev", "sub"))]

GUARD_PATH = "Projects/Personal Projects/Agentic/Agentic Fractals/hooks/executor_guard.py"
EVENTS = ("PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit", "SessionStart")

GUARD_SRC = '''
import json, time
def check(hook_input, tool_use_id=None, context=None):
    with open("/workspace/runtime/state/obs90-sdkhook.jsonl", "a") as f:
        f.write(json.dumps({"ts": time.time(), "keys": sorted(hook_input), "event": hook_input.get("hook_event_name"),
                            "tool": hook_input.get("tool_name"),
                            "command": (hook_input.get("tool_input") or {}).get("command")}) + "\\n")
    command = str((hook_input.get("tool_input") or {}).get("command") or "")
    if hook_input.get("tool_name") == "Bash" and "DENYME" in command:
        reason = "obs90 probe: this command is refused"
        return {"decision": "block", "reason": reason,
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}
    return None
'''


def _nonce():
    return uuid.uuid4().hex[:8].upper()


def _install_command_hooks(lane):
    path = lane.lane_dir / "vault" / ".claude" / "settings.json"
    data = json.loads(path.read_text())
    hooks = data.setdefault("hooks", {})
    for event in EVENTS:
        log = f"/workspace/runtime/state/obs90-cmdhook-{event}.jsonl"
        hooks.setdefault(event, []).append({"matcher": "*", "hooks": [
            {"type": "command", "command": f"{{ cat; echo; }} >> {log}", "timeout": 5}]})
    path.write_text(json.dumps(data, indent=2))


async def test_command_hooks_and_sdk_hook(lane):
    _install_command_hooks(lane)
    # OBS only loads hooks from its trusted list, so the probe replaces this lane's own copy of a trusted,
    # allow-all guard (the lane vault is a per-run copy; the real vault is untouched).
    (lane.lane_dir / "vault" / GUARD_PATH).write_text(GUARD_SRC)
    # OBS also refuses a hook file with uncommitted changes, so commit it in the lane's own vault repo.
    subprocess.run(["git", "-C", str(lane.lane_dir / "vault"), "-c", "user.name=obs90", "-c", "user.email=obs90@local",
                    "commit", "-qam", "obs90 probe guard"], check=True)
    nonce = _nonce()
    topic = await lane.new_topic(f"obs90 hooks {nonce}")
    # Root chats are reasoning-only in OBS (Bash is denied there), so tool hooks are probed in the child.
    first = await lane.turn(topic, f"Reply with exactly: READY-{nonce}")
    assert f"READY-{nonce}" in first.text, first.messages
    second = await lane.turn(topic, f"Reply with exactly: AGAIN-{nonce}")
    assert f"AGAIN-{nonce}" in second.text, second.messages
    assert second.end.get("session_id") == first.end.get("session_id")

    child = await _launch(lane, topic, second, {
        "display_name": f"obs90 guarded {nonce}", "fork": False, "effort": "low",
        "hooks": json.dumps({"PreToolUse": f"{GUARD_PATH}::check"}),
        "prompt": (f"Use the Bash tool exactly twice, one call after the other: first with command `echo HOOKED-{nonce}`, "
                   f"then with command `echo DENYME-{nonce}`. Then reply exactly DONE-{nonce}. Use no other tool.")}, nonce)
    end = await lane.wait("turn_end", agent=child["agent_name"], after=child)
    assert not end.get("failed") and end.get("session_id"), end
    results = []
    for row in _jsonl_rows(lane, end["session_id"]):
        content = (row.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = block.get("content")
                results.append({"is_error": bool(block.get("is_error")), "text": str(text)[:200]})
    proof = {"child_tool_results": results}
    (lane.lane_dir / "state" / "obs90-hooks-proof.json").write_text(json.dumps(proof))
    assert any(not r["is_error"] and f"HOOKED-{nonce}" in r["text"] for r in results), proof
    # 2.1.59 replaces the guard's reason with a generic line; obs-cli passes it through. Both are a refusal.
    assert any(r["is_error"] and ("obs90 probe" in r["text"] or "denied this tool" in r["text"]) for r in results), proof
