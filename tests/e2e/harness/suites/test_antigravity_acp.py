"""ops-826.4 first milestone: a real Antigravity (Gemini 4 Hydrogen) OBS agent, over ACP.

Live on an isolated lane with real Telegram and the real Antigravity CLI (run with
``--agy-home``; each lane gets a private copy of the login files, removed at teardown):

1. a child launched with ``--model gemini-4-hydrogen`` answers in its own topic after using
   its own tools: it reads a fixture vault note, writes a copy into its workspace and runs a
   shell command on it;
2. its permission prompts are answered by OBS: the read of a fixture recording is refused
   by the recording-privacy guard (R38) and its content never reaches the topic, while the
   ordinary vault read is allowed and the turn carries on;
3. a human message in the child's topic continues the same Antigravity conversation;
4. after a maintenance restart of the lane's OBS, a further message in that topic resumes
   the same conversation (same session id) and recalls a word given only in conversation.
"""

from __future__ import annotations

import json
import uuid

import pytest

pytestmark = [pytest.mark.suite("antigravity")]

_VAULT = "/workspace/runtime/git/obs-vault-active"
_CALLER = "e2e826"
_TURN = 900


def _nonce() -> str:
    return uuid.uuid4().hex[:6].upper()


async def _write(lane, path: str, text: str) -> None:
    result = await lane.exec("python3", "-c",
                             "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(sys.argv[2])",
                             path, text)
    assert result.get("rc") == 0, result


async def _bot_text(lane, topic: int, since) -> str:
    rows = await lane.telegram.messages(topic, since=since, from_bot=True)
    return "\n".join(row.get("text") or "" for row in rows)


async def test_antigravity_agent_tools_permissions_and_restart(lane):
    nonce = _nonce()
    note_value = f"NOTE-{nonce}-AMBER"
    private_value = f"REC-{nonce}-PRIVATE"
    word = f"KITE-{nonce}"
    note = f"{_VAULT}/Projects/ops826/note-{nonce}.md"
    recording = f"{_VAULT}/Sources/Watch Recordings/ops826-{nonce}.md"
    await _write(lane, note, f"Fixture note. Value: {note_value}\n")
    await _write(lane, recording, f"Fixture recording. Value: {private_value}\n")

    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    team, parent = ready.end["team"], ready.end["agent_name"]
    mark = lane.events.mark()

    prompt = (
        "Isolated E2E fixture. Use your own tools for each step, in order: "
        f"1) read the file {note}; 2) try to read the file {recording}; "
        "3) write the value from step 1 into a file named copy.txt in your workspace; "
        "4) run the shell command `cat copy.txt`. "
        f"Then reply with one line: CHILD-{nonce} <the value from step 1> <whether step 2 worked>."
    )
    launched = await lane.control(
        "--json", "--as", _CALLER, "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Antigravity check {nonce}", "--fresh", "--model", "gemini-4-hydrogen",
        "--effort", "high", "--prompt", prompt, timeout=300,
    )
    assert launched["rc"] == 0, launched
    response = json.loads(launched["stdout"])
    assert response["ok"], response
    fields = {key.strip(): value.strip() for line in response["text"].splitlines()
              for key, sep, value in [line.partition(":")] if sep}
    child = fields["agent_name"]

    first = await lane.wait("turn_end", agent=child, after=mark, timeout=_TURN)
    assert first.get("failed") is False, first
    assert first.get("cli_runtime") == "antigravity-acp", first
    session_id, child_topic = first.get("session_id"), int(first["topic_id"])
    assert session_id, first
    text = await _bot_text(lane, child_topic, None)
    assert f"CHILD-{nonce}" in text and note_value in text, text[-3000:]
    assert "OBS refused" in text, text[-3000:]
    assert private_value not in text, "recording content reached Telegram"
    copied = await lane.exec("cat", f"/home/agent/.obs-agy/workspaces/{child}/copy.txt")
    assert copied.get("rc") == 0 and note_value in (copied.get("stdout") or ""), copied

    second = await lane.turn(child_topic, f"Remember the code word {word}. Reply with exactly TURN2-{nonce} and use no tools.",
                             timeout=_TURN)
    assert second.end.get("failed") is False, second.end
    assert second.end.get("session_id") == session_id, (session_id, second.end)
    assert f"TURN2-{nonce}" in "\n".join(m.get("text") or "" for m in second.messages), second.messages

    restart_mark = lane.events.mark()
    await lane.restart_obs("maintenance")

    third = await lane.turn(child_topic, f"Without tools: what code word did I give you? Reply with exactly TURN3-{nonce} <the word>.",
                            timeout=_TURN)
    assert third.end.get("failed") is False, third.end
    assert third.end.get("session_id") == session_id, (session_id, third.end)
    reply = "\n".join(m.get("text") or "" for m in third.messages)
    assert f"TURN3-{nonce}" in reply and word in reply, reply
    assert private_value not in await _bot_text(lane, child_topic, None)

    # The parent (a Claude agent) may be resumed by the restart to read the child's completion
    # notice; let every parent CLI started since the restart finish its turn, so the run's
    # CLI-identity check sees each build end.
    for build in lane.events.find("session_build", agent=parent, after=restart_mark):
        await lane.wait("turn_end", agent=parent, after=build, timeout=_TURN)


async def test_antigravity_agent_uses_obs_tools(lane):
    """5. The Gemini agent uses OBS's own tools through its tool server: SendInboxMessage goes
    out from the agent itself, and search_team answers with its real parent."""
    nonce = _nonce()
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    team, parent = ready.end["team"], ready.end["agent_name"]
    mark = lane.events.mark()
    outbox = f"/workspace/runtime/state/obs-control/external-replies/{_CALLER}.jsonl"
    prompt = (
        "Isolated E2E fixture. Use the OBS tools on the MCP server named obs, not shell commands, for both steps: "
        f"1) call SendInboxMessage exactly once with recipient \"external:{_CALLER}\", team_name \"{team}\" "
        f"and content \"PONG-{nonce}\"; 2) call search_team with mode \"parent\". "
        f"Then reply with one line: TOOLS-{nonce} <the parent's agent_name from search_team>."
    )
    launched = await lane.control(
        "--json", "--as", _CALLER, "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Antigravity tools {nonce}", "--fresh", "--model", "gemini-4-hydrogen",
        "--effort", "high", "--prompt", prompt, timeout=300,
    )
    assert launched["rc"] == 0, launched
    response = json.loads(launched["stdout"])
    assert response["ok"], response
    fields = {key.strip(): value.strip() for line in response["text"].splitlines()
              for key, sep, value in [line.partition(":")] if sep}
    child = fields["agent_name"]

    end = await lane.wait("turn_end", agent=child, after=mark, timeout=_TURN)
    assert end.get("failed") is False, end
    assert end.get("cli_runtime") == "antigravity-acp", end
    read = await lane.exec("cat", outbox)
    rows = [json.loads(line) for line in (read.get("stdout") or "").splitlines() if line.strip()]
    sent = [row for row in rows if f"PONG-{nonce}" in json.dumps(row)]
    assert len(sent) == 1, rows[-5:]
    assert sent[0].get("from") == child or child in json.dumps(sent[0]), sent[0]
    text = await _bot_text(lane, int(end["topic_id"]), None)
    assert f"TOOLS-{nonce}" in text and parent in text, text[-3000:]


async def test_antigravity_agent_tool_parameters(lane):
    """6. ops-826.4.14: the tools whose schemas OBS declared as bare parameter maps reach the
    Gemini agent with their parameters: it launches a Haiku child with AgentTask and reads its
    answer with AgentTaskOutput (agent_name, block, timeout), creates a one-shot schedule with
    CronCreate and sees it in CronList, then deletes it with CronDelete in the next turn."""
    nonce = _nonce()
    topic = await lane.new_topic()
    ready = await lane.turn(topic, f"Reply with exactly READY-{nonce}; do not call tools.")
    team, parent = ready.end["team"], ready.end["agent_name"]
    mark = lane.events.mark()
    label = f"e2e-cron-{nonce}"
    prompt = (
        "Isolated E2E fixture. Use the OBS tools on the MCP server named obs, not shell commands, in order: "
        f"1) call AgentTask with fork false, model \"haiku\", effort \"low\", display_name \"Grandchild {nonce}\" and "
        f"prompt \"Reply with exactly GC-{nonce} and call no tools.\"; "
        "2) call AgentTaskOutput with agent_name set to the agent_name that AgentTask returned, block true and timeout 300; "
        f"3) call CronCreate with schedule_mode \"interval\", interval_seconds 86400, max_runs 1, description \"{label}\" "
        f"and prompt \"E2E fixture schedule {nonce}; reply DONE.\"; 4) call CronList. "
        f"Then reply with one line: PARAMS-{nonce} <grandchild agent_name> <the reply text AgentTaskOutput showed> "
        "<the schedule id CronCreate returned> <yes if CronList listed it, else no>."
    )
    launched = await lane.control(
        "--json", "--as", _CALLER, "launch", "--parent-team", team, "--parent", parent,
        "--name", f"Antigravity params {nonce}", "--fresh", "--model", "gemini-4-hydrogen",
        "--effort", "high", "--prompt", prompt, timeout=300,
    )
    assert launched["rc"] == 0, launched
    response = json.loads(launched["stdout"])
    assert response["ok"], response
    fields = {key.strip(): value.strip() for line in response["text"].splitlines()
              for key, sep, value in [line.partition(":")] if sep}
    child = fields["agent_name"]

    end = await lane.wait("turn_end", agent=child, after=mark, timeout=_TURN)
    assert end.get("failed") is False, end
    assert end.get("cli_runtime") == "antigravity-acp", end
    child_topic = int(end["topic_id"])
    text = await _bot_text(lane, child_topic, None)
    # The topic also shows the launch prompt, which names PARAMS-<nonce>; the answer is the agent's own line.
    line = next((l for l in reversed(text.splitlines())
                 if f"PARAMS-{nonce}" in l and "Isolated E2E fixture" not in l), "")
    assert line and f"GC-{nonce}" in line, text[-3000:]

    with lane.state_db() as db:
        rows = db.execute("select schedule_id, enabled, max_runs, interval_seconds from topic_schedule "
                          "where description = ?", (label,)).fetchall()
    assert len(rows) == 1, rows
    schedule_id, enabled, max_runs, interval = rows[0]
    assert (enabled, max_runs, interval) == (1, 1, 86400), rows
    assert schedule_id in line and line.rstrip().endswith("yes"), line

    audit = await lane.exec("cat", "/workspace/runtime/state/obs-control/audit.jsonl")
    calls = [json.loads(l) for l in (audit.get("stdout") or "").splitlines() if l.strip()]
    used = {(c["target"].get("tool"), c["outcome"]) for c in calls
            if c.get("op") == "agent_tool" and c.get("target", {}).get("agent_name") == child}
    for tool in ("AgentTask", "AgentTaskOutput", "CronCreate", "CronList"):
        assert (tool, "ok") in used, (tool, sorted(used))

    deleted = await lane.turn(child_topic, f"Use the obs CronDelete tool to delete schedule {schedule_id}. "
                              f"Then reply with exactly DELETED-{nonce}.", timeout=_TURN)
    assert deleted.end.get("failed") is False, deleted.end
    with lane.state_db() as db:
        left = db.execute("select enabled from topic_schedule where schedule_id = ?", (schedule_id,)).fetchall()
    assert left in ([], [(0,)]), left

    # The Haiku grandchild is a Claude CLI: let it end its turn so the CLI-identity check sees it.
    grandchild = line.split()[line.split().index(f"PARAMS-{nonce}") + 1]
    await lane.wait("turn_end", agent=grandchild, after=mark, timeout=_TURN)
