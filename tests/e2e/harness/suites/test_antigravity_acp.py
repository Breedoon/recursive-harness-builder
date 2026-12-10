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
