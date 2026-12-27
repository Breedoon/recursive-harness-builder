"""obs-137.8: agents on the new core inside the real OBS runtime, with a fake Telegram and a scripted model.

Needs CORE_BIN (the binary) and CORE_STRESS (obs-cli's crates/agent/stress, for its model server).
Every message has to be read once, in order, and answered once in Telegram, also when OBS, the core or both
are killed in between.
"""

from __future__ import annotations

import ctypes
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

if not os.environ.get("CORE_BIN") or not os.environ.get("CORE_STRESS"):
    pytest.skip("needs CORE_BIN and CORE_STRESS", allow_module_level=True)
sys.path.insert(0, os.environ["CORE_STRESS"])

os.environ.setdefault("OBS_CORE", os.environ["CORE_BIN"])
import kit  # noqa: E402

from tests import test_update_table_kill as base  # noqa: E402

base.DRIVER = Path(__file__).parent / "fixtures" / "obs137_core_driver.py"


def fresh(q) -> str:
    """What the agent was told since its last answer."""
    out = []
    for message in reversed(q["body"]["messages"]):
        if message["role"] == "assistant":
            break
        content = message["content"]
        for block in reversed(content if isinstance(content, list) else [{"type": "text", "text": content}]):
            if block["type"] == "tool_result":
                block = {"text": json.dumps(block["content"])}
            out.append(block.get("text", ""))
    return "\n".join(reversed(out))


def model(q):
    """Names what it was told: `M7` is answered with `A7`. `SLOW` and `STUCK` run a command first."""
    text = fresh(q)
    marks = [m for m in re.findall(r"\bM(\d+)\b", text)]
    if "LAUNCH" in text and "tool_use_id" not in json.dumps(q["body"]["messages"][-1]):
        fork = "FORK" in text
        return kit.say(kit.tool("mcp__obs-agent__AgentTask", display_name="Kid", fork=fork,
                                prompt="CHILD " + text.split("LAUNCH", 1)[1].strip()))
    if "STUCK" in text:
        return kit.say(kit.bash("sleep 300"))
    if "SLOW" in text:
        return kit.say(kit.bash("sleep 0.7; echo " + " ".join(f"M{m}" for m in marks)))
    return kit.say(kit.text("Answer: " + " ".join(f"A{m}" for m in marks)), slow=0.01)


class Lane(base.Obs):
    def __init__(self, work: Path) -> None:
        super().__init__(work)
        self.server = kit.Server(*[model] * 100000)
        # Orphans come to this process, so that the guard in conftest knows them as its own.
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)
        self.over = False
        threading.Thread(target=self.bury, daemon=True).start()
        (self.home.parent).mkdir(parents=True, exist_ok=True)
        (self.home.parent / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "made-up", "refreshToken": "made-up", "expiresAt": 9999999999999,
            "scopes": ["user:inference", "user:profile"]}}))

    def start(self, **env) -> None:
        super().start(OBS_CORE_ADDRESS=f"http://127.0.0.1:{self.server.port}", OBS_CORE_SILENCE="5",
                      OBS_CORE_HOOKS=str(self.work / "no-hooks"), OBS_CRASH_RESUME_SNAPSHOT_SECONDS="0.2", **env)

    @property
    def home(self) -> Path:
        return self.work / "home" / ".claude" / "projects"

    def door(self, sql: str) -> list[dict]:
        try:
            with sqlite3.connect(f"file:{self.home / 'door.db'}?mode=ro", uri=True, timeout=10) as db:
                db.row_factory = sqlite3.Row
                return [dict(r) for r in db.execute(sql)]
        except sqlite3.DatabaseError:
            return []

    def files(self) -> list[Path]:
        return sorted(self.home.glob("*/*.jsonl"))

    def read(self) -> list[str]:
        """The messages in the conversations, in order."""
        out = []
        for agent in self.door("SELECT id, path FROM agent"):
            file = (self.home / agent["path"]).parent / f"{agent['id']}.jsonl"
            while file and file.exists():
                rows = kit.rows(file)
                new = {r["id"] for r in rows if r["type"] == "obs-input"}
                out += [m for r in rows if r["type"] == "user" and r["uuid"] in new
                        for m in re.findall(r"\bM\d+\b", json.dumps(r["message"]["content"]).replace("\\n", " "))]
                on = [r["in"] for r in rows if r.get("in")]
                file = file.with_name(f"{on[-1]}.jsonl") if on else None
        return out

    def told(self) -> str:
        path = self.work / "sent.jsonl"
        return "\n".join(json.loads(line)["text"] for line in path.read_text().splitlines()) if path.exists() else ""

    def cores(self) -> list[int]:
        found = []
        for agent in self.door("SELECT running FROM agent WHERE running > 0"):
            try:
                if "obs-core" in os.readlink(f"/proc/{agent['running']}/exe"):
                    found.append(agent["running"])
            except OSError:
                pass  # it ended just now
        return found

    def kill_core(self) -> None:
        for pid in self.cores():
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def bury(self) -> None:
        """A core whose OBS was killed is a child of this process then: wait for it as init would."""
        seen = set()
        while not self.over:
            seen |= set(self.cores())
            for pid in list(seen):
                try:
                    if os.waitpid(pid, os.WNOHANG)[0]:
                        seen.discard(pid)
                except ChildProcessError:
                    pass
            time.sleep(0.03)

    def topic(self, number: int) -> str:
        path = self.work / "told.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return "\n".join(r["text"] for r in rows if r["topic"] == number)

    def answered(self, *marks: int, timeout: float = 40) -> None:
        self.until(lambda: all(re.search(rf"\bA{m}\b", self.told()) for m in marks), f"answers {marks}", timeout)

    def settled(self, timeout: float = 40) -> None:
        self.until(lambda: self.door("SELECT 1 FROM message") and not self.door(
            "SELECT 1 FROM message WHERE state <> 'over' OR (shown = 0 AND read = 1)"), "all over and shown", timeout)

    def settled_but_one(self) -> None:
        self.until(lambda: len(self.door("SELECT 1 FROM message WHERE state <> 'over'")) == 1, "only the child works")

    def exact(self) -> None:
        for file in self.files():
            assert not subprocess.run([os.environ["CORE_BIN"], "rebuild", str(file)], capture_output=True).returncode


@pytest.fixture
def lane(tmp_path):
    (tmp_path / "mode").write_text("on\n")  # Telegram's table delivers again
    one = Lane(tmp_path)
    yield one
    one.stop()
    one.kill_core()
    one.over = True
    one.server.close()
    for reserve in tmp_path.rglob(".obs-reserve"):
        reserve.unlink()


def test_talking(lane):
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    lane.say("M2 SLOW")
    lane.answered(2)
    lane.settled()
    assert lane.read() == ["M1", "M2"]
    assert lane.told().count("A1") == lane.told().count("A2") == 1
    lane.until(lambda: lane.told().count("context:") == 2, "both turns ended in Telegram")
    lane.exact()


def test_messages_while_it_works(lane):
    lane.start()
    lane.say("M1 SLOW")
    lane.until(lambda: "M1" in lane.read(), "it began")
    lane.say("M2 more")
    lane.say("M3 and more")
    lane.answered(1, 2, 3)
    lane.settled()
    assert lane.read() == ["M1", "M2", "M3"]


def test_stop(lane):
    lane.start()
    lane.say("M1 STUCK")
    lane.until(lambda: any(r["type"] == "obs-tool" for f in lane.files() for r in kit.rows(f)), "it works")
    began = time.time()
    lane.say("/stop")
    lane.until(lambda: lane.door("SELECT 1 FROM message WHERE how = 'stopped'"), "stopped", 5)
    assert time.time() - began < 4
    lane.settled()
    time.sleep(1)
    asked = len(lane.server.asked)
    lane.say("M2 next")
    lane.answered(2)
    lane.settled()
    assert lane.read() == ["M1", "M2"] and len(lane.server.asked) == asked + 1


def test_somebody_else_leaves_a_message(lane):
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    lane.settled()
    subprocess.run([os.environ["CORE_BIN"], "send", str(lane.files()[0]), "--from", "helper", "M2 from outside"],
                   check=True, env={**os.environ, "HOME": str(lane.work / "home")})
    lane.answered(2)
    lane.settled()


def test_planned_restart(lane):
    lane.start()
    lane.say("M1 SLOW")
    lane.until(lambda: "M1" in lane.read(), "it began")
    lane.kill()
    lane.start()
    lane.answered(1)
    lane.settled()
    assert lane.read() == ["M1"] and lane.told().count("A1") == 1


def test_return_during_an_old_tool(lane):
    """Review 3: a returning OBS waits for the old process instead of starting one on every poll."""
    lane.server.steps[0] = kit.say(kit.bash("sleep 6; echo M1"))
    lane.start()
    lane.say("M1 first")
    lane.until(lambda: any(r['type'] == 'obs-tool' for f in lane.files() for r in kit.rows(f)), 'tool running')
    previous = lane.cores()
    assert len(previous) == 1
    lane.kill()
    lane.start()
    assert lane.cores() == previous  # Witness the overlap.
    lane.answered(1)
    lane.settled()
    starts = kit.rows(lane.work / 'starts.jsonl')
    assert 1 <= sum(r['pid'] == lane.process.pid for r in starts) <= 2, starts
    assert lane.read() == ['M1'] and lane.told().count('A1') == 1
    assert len(lane.server.asked) == 2


def test_damaged_database(lane):
    """Everything stands still, nothing is lost, and agents are told once. After somebody has mended it by hand
    the message that came meanwhile gets through."""
    (lane.work / "alert-routes.json").write_text('{"trunk": {"team": "boss-team", "agent": "boss"}}')
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    lane.settled()
    lane.until(lambda: not lane.cores(), "its process has ended")
    with (lane.home / "door.db").open("r+b") as file:
        file.write(b"rubbish " * 512)
    inbox = lane.work / "home/.claude/teams/boss-team/inboxes/boss.json"
    told = lambda: inbox.read_text().count("stands still\"") if inbox.exists() else 0
    lane.say("M2 after")
    lane.until(told, "somebody is told")
    time.sleep(5)
    assert told() == 1 and "obs-core mend" in inbox.read_text()
    assert "A2" not in lane.told() and (lane.home / "door.damaged").exists()
    done = subprocess.run([os.environ["CORE_BIN"], "mend", str(lane.home)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    lane.answered(2)
    assert lane.read() == ["M1", "M2"] and lane.told().count("A1") == lane.told().count("A2") == 1


def test_full_disk(lane):
    """There's only room once the space that the core has set aside is given back."""
    shim, flag = lane.work / "full.so", lane.work / "flag"
    subprocess.run(["gcc", "-shared", "-fPIC", "-O1", "-o", shim, Path(os.environ["CORE_STRESS"]) / "full.c", "-ldl"],
                   check=True)
    lane.start(LD_PRELOAD=str(shim), FULL_DIR=str(lane.home), FULL_FLAG=str(flag))
    lane.say("M1 hello")
    lane.answered(1)
    lane.settled()
    lane.until(lambda: not lane.cores(), "its process has ended")
    reserve = next(lane.home.glob("*/.obs-reserve"))
    (lane.home / ".obs-reserve").symlink_to(reserve)
    flag.write_text("")
    lane.say("M2 STUCK")
    lane.until(lambda: "M2" in lane.read(), "it got through")
    lane.until(lambda: any(r["type"] == "obs-tool" for f in lane.files() for r in kit.rows(f)), "it works")
    if not reserve.exists():
        reserve.write_bytes(b"")  # full again
    lane.say("/stop")
    lane.settled()
    flag.unlink()
    lane.say("M3 after")
    lane.until(lambda: "A3" in lane.told(), "the next one is answered")
    assert lane.read() == ["M1", "M2", "M3"]


def test_a_time_of_its_own(lane):
    """Its idle hooks want to be asked again: OBS starts the process, and nothing is shown for it."""
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    lane.settled()
    lane.until(lambda: not lane.cores(), "its process has ended")
    time.sleep(1)
    before = lane.told()
    with sqlite3.connect(lane.home / "door.db", timeout=10) as db:
        db.execute("UPDATE agent SET wake = '2026-01-01T00:00:00.000Z'")
    lane.until(lambda: lane.door("SELECT 1 FROM agent WHERE wake IS NULL"), "the time was taken")
    lane.until(lambda: not lane.cores(), "and it ended again")
    time.sleep(1)
    assert lane.told() == before and len(lane.server.asked) == 1


def test_new_session_in_the_middle(lane):
    """The conversation doesn't fit any more: the agent goes on in a new session, in the same topic."""
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    # Refused for as long as nothing has been cut.
    lane.server.steps[:] = [lambda q: kit.error(413, "too long") if len(lane.files()) == 1 else model(q)] * 1000
    lane.say("M2 next")
    lane.answered(2)
    lane.settled()
    assert len(lane.files()) == 2
    lane.kill()
    lane.start()
    lane.say("M3 after a restart")
    lane.answered(3)
    lane.settled()
    assert [lane.told().count(f"A{n}") for n in (1, 2, 3)] == [1, 1, 1] and len(lane.files()) == 2


def test_told_an_older_session(lane):
    """A resting agent goes on in a new session twice, and OBS still names an older one. It's the same agent
    all the time, OBS starts it, and what somebody leaves for it is read."""
    lane.start()
    lane.say("M1 hello")
    lane.answered(1)
    lane.settled()
    command = lambda *words: subprocess.run([os.environ["CORE_BIN"], *map(str, words)], check=True, timeout=20,
                                            env={**os.environ, "HOME": str(lane.work / "home")})
    names = [lane.door("SELECT path FROM agent")[0]["path"]]
    for name in ("one", "two"):
        command("continue_from", lane.home / names[-1], name)
        lane.until(lambda: lane.door("SELECT path FROM agent")[0]["path"] != names[-1], f"new session {name}", 20)
        names.append(lane.door("SELECT path FROM agent")[0]["path"])
    from obs_agent.core_door import Door
    assert len({Door(lane.home).agent(name) for name in names}) == 1
    command("send", lane.home / names[1], "--from", "helper", "M2 from outside")
    lane.answered(2)
    lane.say("M3 again")
    lane.answered(3)
    lane.settled()
    assert lane.read() == ["M1", "M2", "M3"] and len(lane.door("SELECT id FROM agent")) == 1


@pytest.mark.parametrize("how", ["", "FORK "])
@pytest.mark.parametrize("dies", [False, True])
def test_a_child(lane, how, dies):
    """A child answers in its topic, and its parent hears of it once, also when OBS dies in between."""
    lane.start()
    lane.say(f"M1 LAUNCH {how}M5 SLOW")
    # Before that a crash ends the launch, and the parent hears that its child was cut off.
    lane.until(lambda: len(lane.door("SELECT DISTINCT agent FROM message")) == 2, "the child has its task")
    if dies:
        lane.kill()
        lane.start()
    lane.until(lambda: "A5" in lane.topic(1001), "the child's answer")
    lane.until(lambda: any("child" in str(r["sender"]) for r in lane.door("SELECT sender FROM message")), "its report")
    lane.settled()
    time.sleep(1)
    assert len(lane.door("SELECT 1 FROM message WHERE sender LIKE '%child%'")) == 1
    assert lane.topic(1001).count("A5") == 1, lane.topic(1001)
    assert "failed" not in lane.topic(1001) and "error" not in lane.topic(1001)


def test_stop_tree(lane):
    lane.start()
    lane.say("M1 LAUNCH M5 STUCK")
    child = lambda: [f for f in lane.files() if any("CHILD" in json.dumps(r) and r["type"] == "user" for r in kit.rows(f))
                     and any(r["type"] == "obs-tool" for r in kit.rows(f))]
    lane.until(child, "the child works")
    lane.settled_but_one()
    lane.say("/stop_tree")
    lane.until(lambda: lane.door("SELECT 1 FROM message WHERE how = 'stopped'"), "stopped", 5)
    lane.settled()
    time.sleep(2)
    assert not lane.cores()


@pytest.mark.parametrize("after", [0, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5])
def test_stop_tree_while_it_launches(lane, after):
    """Whenever the stop comes: nothing of the tree works on, and nothing begins later."""
    lane.start()
    lane.say("M1 LAUNCH M5 STUCK")
    lane.until(lambda: lane.door("SELECT 1 FROM message WHERE state = 'open'"), "it works")
    time.sleep(after)
    lane.say("/stop_tree")
    lane.until(lambda: lane.door("SELECT 1 FROM message WHERE how = 'stopped'"), "stopped", 5)
    lane.settled()
    time.sleep(3)
    lane.settled()
    assert not lane.cores()


def test_restart_without_resuming(lane):
    lane.start()
    lane.say("M1 STUCK")
    lane.until(lambda: any(r["type"] == "obs-tool" for f in lane.files() for r in kit.rows(f)), "it works")
    lane.say("/restart plain")
    lane.process.wait(20)
    lane.start()
    lane.settled()
    time.sleep(2)
    assert [r["how"] for r in lane.door("SELECT how FROM message WHERE goes <> 'work'")] == ["stopped"]
    asked = len(lane.server.asked)
    lane.say("M2 next")
    lane.answered(2)
    assert len(lane.server.asked) == asked + 1


def test_restart_after_a_long_outage(lane):
    """What stood still for too long isn't started again, and the next message gets a turn of its own."""
    lane.start()
    lane.say("M1 STUCK")
    lane.until(lambda: any(r["type"] == "obs-tool" for f in lane.files() for r in kit.rows(f)), "it works")
    lane.kill()
    lane.kill_core()
    time.sleep(4)
    asked = len(lane.server.asked)
    lane.start(OBS_MAINTENANCE_RESUME_MAX_AGE_SECONDS="3")
    lane.settled()
    time.sleep(2)
    assert [r["how"] for r in lane.door("SELECT how FROM message WHERE goes <> 'work'")] == ["stopped"]
    lane.say("M2 next")
    lane.answered(2)
    assert len(lane.server.asked) == asked + 1


def test_launch_after_a_stop(lane):
    """The topic for the child takes a while, and the turn is stopped meanwhile: no child, not even when the
    next message is being worked on by then."""
    lane.start(SLOW_TOPICS="3")
    lane.say("M1 LAUNCH M5 child")
    lane.until(lambda: any(r["type"] == "obs-tool" for f in lane.files() for r in kit.rows(f)), "it launches")
    time.sleep(0.5)
    lane.say("/stop")
    lane.until(lambda: lane.door("SELECT 1 FROM message WHERE how = 'stopped'"), "stopped", 5)
    lane.say("M2 SLOW")
    lane.answered(2)
    time.sleep(4)
    assert lane.read() == ["M1", "M5", "M2"] and len(lane.door("SELECT 1 FROM agent")) == 1


def test_saved_stop_marks_the_core_before_recovery(lane):
    lane.server.steps[0] = kit.silence(30, True)
    lane.start(CUT_AFTER_RECORDED_STOP="1")
    lane.say("M1 interrupted")
    lane.until(lambda: len(lane.server.asked) == 1, "first request is in flight")
    stop_id = lane.say("/stop")
    assert lane.process.wait(10) == -9
    assert lane.state_of(stop_id) == "new"
    lane.kill_core()
    lane.until(lambda: not lane.cores(), "old core is gone")
    lane.start()
    lane.until(lambda: lane.state_of(stop_id) == "done", "the saved stop was handled")
    lane.settled()
    assert [r["how"] for r in lane.door("SELECT how FROM message WHERE goes <> 'work'")] == ["stopped"]
    assert len(lane.server.asked) == 1 and "A1" not in lane.told()
    lane.say("M3 after stop")
    lane.answered(3)
    lane.settled()
    assert lane.read() == ["M1", "M3"] and len(lane.server.asked) == 2


def test_telegram_does_not_confirm_a_batch_when_the_door_is_busy(lane):
    lane.start(PAUSE_INBOUND="1")
    first = lane.say("M1 first")
    lane.answered(1)
    lane.settled()
    lane.until(lambda: lane.confirmed(first), "first polling offset confirmed")
    with sqlite3.connect(lane.home / "door.db", timeout=10) as writer:
        writer.execute("BEGIN IMMEDIATE")
        wanted = lane.say("M2 before storage")
        lane.until(lambda: lane.confirmed(wanted) or "[polling_retry]" in (lane.work / "obs.log").read_text(),
                   "poller tried to persist while a writer had the door", 10)
        assert lane.state_of(wanted) is None
        falsely_confirmed = lane.confirmed(wanted)
        lane.kill()
    lane.start()
    lane.say("M3 after restart")
    lane.answered(3)
    lane.settled()
    assert not falsely_confirmed and lane.read() == ["M1", "M2", "M3"], (falsely_confirmed, lane.read())
    lane.answered(2)


@pytest.mark.parametrize("restart", [False, True], ids=["same-process", "restart-before-command-receipt"])
def test_scoped_stop_does_not_cover_a_later_door_message(lane, restart):
    import signal

    lane.server.steps[0] = kit.silence(30, True)
    lane.start(HOLD_SECOND_STOP="1")
    lane.say("M1 interrupted")
    lane.until(lambda: len(lane.server.asked) == 1, "first request is in flight")
    pid, = lane.cores()
    os.kill(pid, signal.SIGSTOP)
    try:
        stop_id = lane.say("/stop all")
        lane.until(lambda: (lane.work / "between-stops").exists(), "scoped door stop has committed")
        assert lane.door("SELECT stop FROM message WHERE state='open'")[0]["stop"] is not None
        subprocess.run([os.environ["CORE_BIN"], "send", str(lane.files()[0]), "--id", "later-peer",
                        "--from", "peer", "M2 after the scoped stop"],
                       check=True, timeout=8, env={**os.environ, "HOME": str(lane.work / "home")})
        if restart:
            assert lane.state_of(stop_id) == "new"
            lane.kill()
            lane.kill_core()
            lane.until(lambda: not lane.cores(), "old core is gone")
            lane.start()
        else:
            (lane.work / "release-stop").touch()
        lane.until(lambda: lane.state_of(stop_id) == "done", "the scoped stop was handled")
        assert lane.door("SELECT stop FROM message WHERE id='later-peer'") == [{"stop": None}]
    finally:
        if pid in lane.cores():
            os.kill(pid, signal.SIGCONT)
    lane.answered(2)
    lane.settled()
    assert lane.read() == ["M1", "M2"] and len(lane.server.asked) == 2
    assert [r["how"] for r in lane.door("SELECT how FROM message WHERE goes <> 'work' ORDER BY n")] == [
        "stopped", "answered"]


@pytest.mark.parametrize("seed", range(int(os.environ.get("ROUNDS", 3))))
def test_killed_at_any_moment(lane, seed):
    """OBS, the core or both die while messages and stops come. Each message once, in order; each answer once."""
    random.seed(seed)
    lane.start()
    marks = list(range(1, 13))
    for mark in marks:
        lane.say(f"M{mark}" + random.choice(["", " SLOW", ""]))
        time.sleep(random.random() * 0.8)
        dice = random.random()
        if dice < 0.35:
            lane.kill()
        if dice < 0.15 or dice > 0.85:
            lane.kill_core()
        if dice < 0.35:
            time.sleep(random.random() * 0.5)
            lane.start()
    lane.until(lambda: set(lane.read()) == {f"M{m}" for m in marks}, "all read", 60)
    lane.settled(60)
    assert lane.read() == [f"M{m}" for m in marks]
    lane.answered(*marks)
    time.sleep(1)
    told = lane.told()
    twice = [m for m in marks if len(re.findall(rf"\bA{m}\b", told)) > 1]
    assert len(twice) <= 1, (twice, told)  # Telegram had it, and OBS died before it heard so
    lane.exact()
