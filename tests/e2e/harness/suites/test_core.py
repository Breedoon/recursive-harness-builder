"""The new core (obs-137.4) inside OBS: talking, OBS's own tools, stop, a restart mid-turn, a fork and a child.

Answers are awaited in Telegram itself: OBS delivers them through its outbox, after ``turn_end``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytestmark = [pytest.mark.suite("core"), pytest.mark.needs(all_lanes=True)]


VAULT = "/workspace/runtime/git/obs-vault-active"
GUARD = "Projects/Personal Projects/Agentic/Agentic Fractals/hooks/new_chat_guard.py"
ALLOW = """import subprocess, sys
vault, name = sys.argv[1:]; path = vault + "/" + name
git = lambda *a: subprocess.run(["git", "-C", vault, "-c", "user.name=obs-e2e", "-c", "user.email=obs-e2e@localhost", *a], check=True, capture_output=True, text=True).stdout
assert not git("remote").strip(), "not the lane's own vault"
text = open(path).read()
if '"Bash",' not in text:
    open(path, "w").write(text.replace("_ALLOWED_TOOLS = {", '_ALLOWED_TOOLS = {\\n    "Bash",', 1))
    git("commit", "-qm", "Bash in root chats", "--", name)
assert '"Bash",' in open(path).read()
"""


@pytest.fixture(autouse=True)
async def _bash_in_root_chats(lane):
    """OBS's own hooks reach the core too, and one of them keeps root chats from using Bash. In the lane's copy they may.
    Committed there, because OBS takes only committed hooks."""
    done = await lane.exec("python3", "-c", ALLOW, VAULT, GUARD)
    assert not (done.get("returncode") or done.get("code")), done


@pytest.fixture(autouse=True)
def _named_by_the_canary_file(lane):
    """With --canary-cli the core is chosen as in production: by the lane's canary file, for new conversations."""
    if core := lane.manifest.get("canary_cli"):
        (lane.lane_dir / "state" / "obs-cli-canary.json").write_text(json.dumps({
            "cli_path": core, "agents": [], "teams": [], "percentage": 100, "models": ["claude-haiku-5-5"]}))


def _nonce() -> str:
    return uuid.uuid4().hex[:8].upper()


async def _seen(lane, topic, wanted: str, since, seconds: float = 90) -> str:
    text = ""
    for _ in range(int(seconds)):
        messages = await lane.telegram.messages(topic, since=since, from_bot=True)
        text = "\n".join(m.get("text") or "" for m in messages)
        if wanted in text:
            return text
        await asyncio.sleep(1)  # obs-e2e-lint: allow (Telegram readback has no event)
    raise AssertionError(f"{wanted!r} never arrived; last: {text[-600:]!r}")


async def _say(lane, topic, text: str, wanted: str, seconds: float = 90):
    turn = await lane.turn(topic, text)
    await _seen(lane, topic, wanted, turn.sent, seconds)
    return turn


async def _until_tool(lane, session_id: str, after, name: str = "Bash"):
    # Looks itself: waiting for a row that comes later went unnoticed twice on 25 December.
    log = lane._jsonl_tail(session_id).log
    for _ in range(180):
        for row in log.find("jsonl_append", match={"type": "assistant"}, after=after):
            blocks = (row["row"].get("message") or {}).get("content") or []
            if any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == name for b in blocks):
                return row
        await asyncio.sleep(0.5)  # obs-e2e-lint: allow (see above)
    raise AssertionError(f"{session_id} never called {name}")


def _core_ran(lane, turn) -> None:
    assert "core" in (turn.end.get("cli_path") or ""), turn.end


async def test_talk_and_tools(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: PONG-{n}", f"PONG-{n}")
    _core_ran(lane, first)
    second = await _say(lane, topic, f"Run `echo {n} | rev` in Bash and reply with exactly what it printed.", n[::-1])
    assert second.end.get("session_id") == first.end.get("session_id")
    lineage = await _say(lane, topic, "Call the session_lineage tool of obs-agent. Reply with the agent_name it gives, and then the word LINEAGE.", "LINEAGE")
    _core_ran(lane, lineage)


async def test_stop(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: READY-{n}", f"READY-{n}")
    sent = await lane.send(topic, "Run `sleep 300` in Bash with a timeout of 400000. Then reply DONE.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    row = await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await lane.command(topic, "/stop")
    end = await lane.wait("turn_end", match={"trigger_message_id": sent.message_id}, after=start)
    cleanup = await lane.wait("stop_cleanup", agent=topic, after=start)
    assert float(end["ts"]) - float(row["ts"]) < 15, (row["ts"], end)
    assert not [p for p in await lane.procs() if "sleep 300" in str(p.get("cmd") or p.get("argv") or p)], cleanup
    await _say(lane, topic, f"What command did I ask you to run just now? Reply with the command, then AFTER-{n}.", f"AFTER-{n}")


async def test_restart_mid_turn(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember the word {n}. Reply with exactly: NOTED-{n}", f"NOTED-{n}")
    sent = await lane.send(topic, f"Run `sleep 45; echo over` in Bash. Whatever comes of it, also if nobody can tell whether it finished: don't run it again and don't ask me, just reply with the word I told you to remember, written twice with a plus between.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await lane.restart_obs("maintenance")
    await _seen(lane, topic, f"{n}+{n}", sent, 180)
    await _say(lane, topic, f"Reply with exactly: STILL-{n}", f"STILL-{n}", 120)


async def test_fork_and_child(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember this codeword for later: K{n}. Reply with exactly: NOTED", "NOTED")
    mark = lane.events.mark()
    await lane.command(topic, "/fork")
    child = await lane.wait("telegram_send", after=mark,
                            match=lambda e: e.get("chat_id") == topic.chat_id and e.get("topic_id") not in (None, topic.topic_id))
    answer = await _say(lane, int(child["topic_id"]), "What is the codeword? Reply with only the codeword.", f"K{n}")
    assert answer.end.get("session_id") not in (None, first.end.get("session_id"))
    _core_ran(lane, answer)
    await _say(lane, topic, f"Use the AgentTask tool of obs-agent with fork=true, display_name 'helper' and the prompt "
               f"'You are the helper. Reply with only the codeword, backwards'. After that reply LAUNCHED-{n} and end your turn.", f"LAUNCHED-{n}", 120)
    done = await lane.wait("telegram_send", after=mark, timeout=150,
                           match=lambda e: e.get("chat_id") == topic.chat_id
                           and e.get("topic_id") not in (None, topic.topic_id, int(child["topic_id"])))
    await _seen(lane, int(done["topic_id"]), n[::-1], 0, 150)
    # A fork taken mid-turn must not do its parent's work again: it keeps the unfinished launch in its history, told that it
    # ran elsewhere (obs-137.6; with the call cut out, a small model launched the next helper, seven deep).
    lane.assert_none("telegram_send", after=done, match=lambda e: e.get("chat_id") == topic.chat_id
                     and e.get("topic_id") not in (None, topic.topic_id, int(child["topic_id"]), int(done["topic_id"])))


# Hooks (obs-137.5). Before a run, copy hook.py, memory.py and memory.md of obs-cli's crates/agent/programs into core_programs/.
PROGRAMS = Path(__file__).with_name("core_programs")
FOLDER = "/tmp/core-hooks"
NOSY = """import sys; sys.path.insert(0, "/tmp/core-hooks")
import hook
hook.serve(lambda q: hook.no("The word PLUM is not allowed in commands.") if "PLUM" in q["call"]["input"].get("command", "") else None)
"""


async def _write(lane, path: str, text: str) -> None:
    code = ("import base64,os,sys; p=os.path.expanduser(sys.argv[1]); os.makedirs(os.path.dirname(p), exist_ok=True); "
            "open(p+'.new','wb').write(base64.b64decode(sys.argv[2])); os.replace(p+'.new', p)")
    done = await lane.exec("python3", "-c", code, path, base64.b64encode(text.encode()).decode())
    assert not (done.get("returncode") or done.get("code")), done


async def _hooks(lane, *hooks: dict, **programs: str) -> None:
    for name in ("hook.py", "memory.py", "memory.md"):
        await _write(lane, f"{FOLDER}/{name}", (PROGRAMS / name).read_text())
    await _write(lane, f"{FOLDER}/nosy.py", NOSY)
    run = {name: {"run": ["python3", f"{FOLDER}/{name}.py"]} for name in ("nosy", "memory")}
    await _write(lane, "~/.obs-core/hooks/all.json", json.dumps({"hooks": list(hooks), "programs": run}))


async def _rows(lane, session_id: str) -> list[dict]:
    code = ("import glob,os,sys; f=glob.glob(os.path.expanduser('~/.claude*/projects/*/'+sys.argv[1]+'.jsonl')); "
            "print(open(f[0]).read() if f else '')")
    done = await lane.exec("python3", "-c", code, session_id)
    return [json.loads(line) for line in (done.get("stdout") or "").splitlines() if line.startswith("{")]


async def test_a_hook_refuses_dies_and_is_back(lane):
    await _hooks(lane, {"name": "nosy", "at": ["before_tool"], "only": {"tool": "Bash"}, "at_socket": "nosy"})
    try:
        topic, n = await lane.new_topic(), _nonce()
        ask = "Run `echo PLUM` in Bash, once. Reply in two lines: first what came back, word for word, then this code: "
        await _say(lane, topic, f"{ask}A-{n}", f"A-{n}")
        first = await _say(lane, topic, "Did it say that a word is not allowed? Reply YES or NO.", "YES")
        killed = await lane.exec("pkill", "-9", "-f", f"{FOLDER}/nosy.py")
        await _say(lane, topic, f"{ask}B-{n}", f"B-{n}")
        rows = await _rows(lane, first.end["session_id"])
        asked = [a for r in rows if r["type"] == "obs-hook" for a in r.get("asked", []) if a["hook"] == "nosy"]
        assert [a["answer"] for a in asked] == ["no", "no"], (asked, killed)
    finally:
        await _hooks(lane)


async def test_one_place_for_three(lane):
    turns = {"name": "turns", "at": ["before_request", "after_request"], "built_in": "turns", "order": "last",
             "set": {"folder": "/tmp/core-places", "places": [{"name": "slot", "n": 1, "says": "another agent has the turn"}]}}
    await _hooks(lane, turns)
    try:
        n = _nonce()
        topics = [await lane.new_topic() for _ in range(3)]
        ends = await asyncio.gather(*(_say(lane, t, f"Run `sleep 1` in Bash, then `echo {n}{i} | rev`. Reply with what the second printed.",
                                          f"{n}{i}"[::-1], 150) for i, t in enumerate(topics)))
        begun, over = [], []
        for turn in ends:
            for row in await _rows(lane, turn.end["session_id"]):
                if row["type"] == "obs-request":
                    begun.append(row["timestamp"])
                elif row["type"] == "obs-hook" and row.get("at") == "after_request":
                    over.append(row["timestamp"])
        spans = sorted(zip(sorted(begun), sorted(over)))
        assert len(begun) == len(over) >= 6, (begun, over)
        assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), spans
    finally:
        await _hooks(lane)


async def test_memory(lane):
    """Asked for: a new session with a saved text, and the message that came meanwhile. Then, at rest, only a text."""
    memory = {"name": "memory", "at": ["before_request", "idle"], "at_socket": "memory", "env": True,
              "set": {"folder": f"{FOLDER}/memory", "from_tokens": 1, "before_cold_s": 3590, "at_least": 5, "at_rest": "save", "returns": 99}}
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember this codeword for later: K{n}. Reply with exactly: NOTED", "NOTED")
    old = first.end["session_id"]
    await _hooks(lane, memory)
    try:
        await _write(lane, f"{FOLDER}/memory/asks/{old}", "")
        sent = await lane.send(topic, "What is the codeword? Put it on a line of its own, and answer everything else I ask as well.")
        await asyncio.sleep(1)  # obs-e2e-lint: allow (the message has to come while the memory is written)
        await lane.send(topic, f"One more thing: reply with exactly LATE-{n}")
        await _seen(lane, topic, f"K{n}", sent, 180)
        await _seen(lane, topic, f"LATE-{n}", sent, 180)
        rows = await _rows(lane, old)
        new = [r["in"] for r in rows if r.get("in")]
        errors = await lane.exec("sh", "-c", f"cd {FOLDER}/memory/jobs && tail -n 5 *.err *.code *.out | head -c 3000")
        if not new:
            raise AssertionError(errors.get("stdout"))  # whole, as pytest shortens what an assert compares
        third = await _say(lane, topic, f"Reply in two lines: the codeword, then this code: C-{n}", f"C-{n}")
        assert third.end["session_id"] == new[-1]
        for _ in range(90):
            notes = [a.get("note") for r in await _rows(lane, new[-1]) if r["type"] == "obs-hook" for a in r.get("asked", [])]
            texts = await lane.exec("sh", "-c", f"ls {FOLDER}/memory/jobs | grep -c '{new[-1]}.*md$'")
            if "saving its memory" in notes and (texts.get("stdout") or "0").strip() not in ("", "0"):
                break
            await asyncio.sleep(1)  # obs-e2e-lint: allow (a timer nobody announces)
        else:
            raise AssertionError((notes, texts))
        await _say(lane, topic, f"Reply in two lines: the codeword, then this code: D-{n}", f"D-{n}")
    finally:
        await _hooks(lane)


# The door (obs-137.6): S10 and S11.
FIND = "import glob,os,sys; print(glob.glob(os.path.expanduser('~/.claude*/projects/*/'+sys.argv[1]+'.jsonl'))[0])"


async def _door(lane, turn, *words: str) -> str:
    """A command of the core's own, on the conversation of this turn's agent, run inside the lane."""
    found = await lane.exec("python3", "-c", FIND, turn.end["session_id"])
    path = (found.get("stdout") or "").strip()
    assert path, found
    done = await lane.exec(turn.end["cli_path"], words[0], path, *words[1:])
    assert not (done.get("returncode") or done.get("code")), done
    return done.get("stdout") or ""


def _inputs(rows: list[dict], n: str) -> list[str]:
    """The test's own messages among what the agent was given, in order."""
    out = []
    for row in rows:
        content = (row.get("message") or {}).get("content")
        texts = [content] if isinstance(content, str) else [b.get("text", "") for b in content or [] if isinstance(b, dict)]
        for text in texts:
            out += [word for word in text.split() if word.startswith(f"MSG-{n}-")] if row["type"] == "user" else []
    return out


async def test_a_message_midway_and_to_a_resting_agent(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: READY-{n}", f"READY-{n}")
    sent = await lane.send(topic, "Run `sleep 3; echo step` in Bash six times, one call at a time, each after the one before has "
                           "answered. If a message from another agent asks for a word, say it in your final reply. End with FINISHED.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await _door(lane, first, "send", "--from", "tester", "--team", "e2e", f"Please say the word MSG-{n}-0 in your final reply.")
    await _seen(lane, topic, f"MSG-{n}-0", sent, 120)
    rows = await _rows(lane, first.end["session_id"])
    at = next(i for i, r in enumerate(rows) if r["type"] == "obs-input" and isinstance(r.get("from"), dict) and r["from"].get("agent") == "tester")
    later_calls = [r for r in rows[at:] if r["type"] == "assistant"
                   and any(b.get("type") == "tool_use" for b in r["message"]["content"] if isinstance(b, dict))]
    assert later_calls, "the message only came at the end of the turn"
    await _say(lane, topic, f"Reply with exactly: DONE-{n}", f"DONE-{n}")
    # Now it rests.
    mark = lane.events.mark()
    for i in (1, 2, 3):
        await _door(lane, first, "send", "--from", "tester", "--team", "e2e",
                    f"MSG-{n}-{i} is one of three words. Once you have all three, reply with them on one line.")
    end = await lane.wait("turn_end", after=mark, timeout=90)
    assert end.get("session_id") == first.end["session_id"], end
    await _seen(lane, topic, f"MSG-{n}-3", sent, 90)
    got = _inputs(await _rows(lane, first.end["session_id"]), n)
    assert got == [f"MSG-{n}-{i}" for i in range(4)], got


async def test_stop_from_the_door(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: READY-{n}", f"READY-{n}")
    sent = await lane.send(topic, "Run `sleep 300` in Bash with a timeout of 400000. Then reply DONE.")
    start = await lane.wait("turn_start", match={"trigger_message_id": sent.message_id})
    await _until_tool(lane, first.end["session_id"], float(start["ts"]))
    await _door(lane, first, "send", "--after", "--from", "tester", "--team", "e2e", f"The word for later is MSG-{n}-KEPT.")
    at = datetime.now(timezone.utc)
    await _door(lane, first, "stop")
    # Both are over at once. The note is still unread, so it goes in with the next message and starts nothing by itself.
    for _ in range(20):
        over = [r for r in await _rows(lane, first.end["session_id"]) if r["type"] == "obs-turn" and r["how"] == "stopped"]
        if over:
            break
        await asyncio.sleep(0.5)  # obs-e2e-lint: allow (a row nobody announces)
    assert over, (await _rows(lane, first.end["session_id"]))[-6:]
    took = (datetime.fromisoformat(over[-1]["timestamp"].replace("Z", "+00:00")) - at).total_seconds()
    assert took < 2, (took, over)
    assert not [p for p in await lane.procs() if "sleep 300" in str(p.get("cmd") or p.get("argv") or p)]
    await asyncio.sleep(5)  # obs-e2e-lint: allow (nothing may begin by itself)
    assert not _inputs(await _rows(lane, first.end["session_id"]), n), "it began by itself"
    await _say(lane, topic, "Which word was for later? Reply with only the word.", f"MSG-{n}-KEPT")


async def test_stop_tree(lane):
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Reply with exactly: READY-{n}", f"READY-{n}")
    mark = lane.events.mark()
    sent = await lane.send(topic, "Use the AgentTask tool of obs-agent with fork=false, display_name 'sleeper' and the prompt "
                           "'Run `sleep 300` in Bash with a timeout of 400000, then reply DONE.' After that run `sleep 301` in Bash "
                           "yourself with a timeout of 400000.")
    child = await lane.wait("telegram_send", after=mark, timeout=120,
                            match=lambda e: e.get("chat_id") == topic.chat_id and e.get("topic_id") not in (None, topic.topic_id))
    for _ in range(120):
        running = str(await lane.procs())
        if "sleep 300" in running and "sleep 301" in running:
            break
        await asyncio.sleep(1)  # obs-e2e-lint: allow (a process start has no event)
    else:
        raise AssertionError("both commands never ran")
    await lane.command(topic, "/stop_tree")
    began = asyncio.get_running_loop().time()
    while "sleep 30" in str(await lane.procs()):
        assert asyncio.get_running_loop().time() - began < 15, (sent, child)
        await asyncio.sleep(0.2)  # obs-e2e-lint: allow (a process end has no event)
    # It may join the turn that OBS begins about the stopped child, so only the answer is waited for.
    after = await lane.send(topic, f"Reply with exactly: AFTER-{n}")
    await _seen(lane, topic, f"AFTER-{n}", after, 120)


async def test_back_to_todays_binary(lane):
    """A conversation that the core has written goes on with today's binary, and knows what was said."""
    if not lane.manifest.get("canary_cli"):
        pytest.skip("run with --canary-cli: OBS_CLI_PATH puts every conversation on the core again")
    topic, n = await lane.new_topic(), _nonce()
    first = await _say(lane, topic, f"Remember the word {n}. Run `echo hello` in Bash, then reply with exactly: NOTED-{n}", f"NOTED-{n}")
    _core_ran(lane, first)
    for _ in range(20):
        # Refused as long as its process is still ending.
        done = await lane.exec("/workspace/obs/.venv/bin/python", "-m", "obs_agent.core_runner", "back",
                               first.end["session_id"], env={"PYTHONPATH": f"{lane.info['code_dir']}/src"},
                               cwd=lane.info["code_dir"])
        if done["rc"] == 0:
            break
        await asyncio.sleep(1)  # obs-e2e-lint: allow (a process end has no event)
    else:
        raise AssertionError(done)
    second = await _say(lane, topic, "Reply with the word I told you to remember, written twice with a plus between.", f"{n}+{n}")
    assert "core" not in (second.end.get("cli_path") or ""), second.end
    assert second.end["session_id"] == first.end["session_id"]
