"""obs-145: kill -9 (and a planned restart) while Daniel's messages are on their way.

Each case starts a real OBS Telegram runtime in its own process group (see
fixtures/obs145_kill_driver.py), kills it at a chosen moment, starts it again
and reads what the agent was given. No network, no real model.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

DRIVER = Path(__file__).parent / "fixtures" / "obs145_kill_driver.py"
CHAT = -100123
NOTE = "you may have read this already"


class Obs:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.process: subprocess.Popen | None = None
        self.next_update = 10
        self.next_message = 100
        (work / "feed").mkdir()
        (work / "state").mkdir()

    def start(self, **env) -> None:
        (self.work / "ready").unlink(missing_ok=True)
        clean = {**os.environ, "OBS_SHUTDOWN_SENTINEL": str(self.work / "shutdown-sentinel"),
                 "HOME": str(self.work / "home"),
                 "OBS_ALERT_ROUTES": str(self.work / "alert-routes.json"),
                 "OBS_UPDATE_TABLE_MODE_FILE": str(self.work / "mode"), **env}
        clean.pop("CLAUDE_CONFIG_DIR", None)
        with (self.work / "obs.log").open("a") as out:
            self.process = subprocess.Popen(
                [sys.executable, str(DRIVER), str(self.work)], env=clean, stdout=out, stderr=out,
                start_new_session=True,
            )
        self.until(lambda: (self.work / "ready").exists(), "start")

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(10)

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.kill()

    def until(self, check, what: str, timeout: float = 30) -> None:
        deadline = time.time() + timeout
        while not check():
            assert time.time() < deadline, f"timed out: {what}\n{(self.work / 'obs.log').read_text()[-4000:]}"
            time.sleep(0.05)

    def say(self, text: str | None = None, *, edited: bool = False, number: int | None = None, **extra) -> int:
        update_id, self.next_update = self.next_update, self.next_update + 1
        if number is None:
            number, self.next_message = self.next_message, self.next_message + 1
        message = {
            "message_id": number, "date": int(time.time()), "message_thread_id": 7, "is_topic_message": True,
            "chat": {"id": CHAT, "type": "supergroup", "is_forum": True, "title": "t"},
            "from": {"id": 1000, "is_bot": False, "first_name": "D"}, **extra,
        }
        if text is not None:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        update = {"update_id": update_id, ("edited_message" if edited else "message"): message}
        path = self.work / "feed" / f"{update_id}.json"
        path.with_suffix(".tmp").write_text(json.dumps(update))
        path.with_suffix(".tmp").replace(path)
        return update_id

    def confirmed(self, update_id: int) -> bool:
        path = self.work / "confirmed"
        offset = path.read_text() if path.exists() else ""
        return bool(offset) and int(offset) > update_id

    def rows(self) -> dict[int, str]:
        path = self.work / "home" / ".claude" / "projects" / "door.db"
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            return dict(conn.execute("SELECT id, state FROM telegram"))

    def received(self, pid: int | None = None) -> list[str]:
        path = self.work / "received.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return ["\n".join(r["texts"]) for r in rows if pid is None or r["pid"] == pid]

    def got(self, marker: str, pid: int | None = None) -> int:
        return sum(text.count(marker) for text in self.received(pid))

    def sent(self, marker: str) -> int:
        path = self.work / "sent.jsonl"
        return path.read_text().count(marker) if path.exists() else 0

    def state_of(self, update_id: int) -> str | None:
        try:
            return self.rows().get(update_id)
        except sqlite3.OperationalError:
            return None


@pytest.fixture
def obs(tmp_path):
    lane = Obs(tmp_path)
    (tmp_path / "mode").write_text("on\n")
    yield lane
    lane.stop()


def _photo(caption: str) -> dict:
    return {"caption": caption, "media_group_id": "g1",
            "photo": [{"file_id": caption, "file_unique_id": caption, "width": 1, "height": 1}]}


VOICE = {"voice": {"file_id": "v", "file_unique_id": "v", "duration": 5}}


def _on_the_way(obs: Obs, kind: str) -> tuple[list[int], list[str]]:
    """Put a message on its way and return (update ids, texts the agent must get)."""
    if kind == "text":
        return [obs.say("M-TEXT")], ["M-TEXT"]
    if kind == "split":
        return [obs.say("M-PART1 " + "a" * 4000), obs.say("M-PART2")], ["M-PART1", "M-PART2"]
    if kind == "album":
        return [obs.say(None, **_photo("M-PHOTO1")), obs.say(None, **_photo("M-PHOTO2"))], ["M-PHOTO1", "M-PHOTO2"]
    if kind == "voice":
        number = obs.next_message
        return [obs.say(None, **VOICE)], [f"media {number}"]
    busy = obs.say("SLOW first")
    obs.until(lambda: obs.got("SLOW first") == 1, "busy agent")
    return [busy, obs.say("M-QUEUED")], ["SLOW first", "M-QUEUED"]


KINDS = ["text", "split", "album", "voice", "busy"]


@pytest.mark.parametrize("kind", KINDS)
def test_kill_while_on_the_way(obs, kind):
    obs.start()
    updates, markers = _on_the_way(obs, kind)
    obs.until(lambda: obs.confirmed(updates[-1]), "Telegram may forget it")
    time.sleep(0.4)  # in a buffer, the transcriber or the queue
    if kind == "busy":
        assert obs.got("M-QUEUED") == 0
    first = obs.process.pid
    obs.kill()
    (obs.work / "voice-ready").touch()
    obs.start()
    later = obs.process.pid
    obs.until(lambda: all(obs.got(m, later) for m in markers if m != "SLOW first"), "each reaches its agent")
    obs.until(lambda: all(obs.state_of(u) == "done" for u in updates), "done after the turn")
    if kind != "busy":
        assert obs.got(markers[0], first) == 0
        if kind != "voice":  # a voice message is resumed by the voice path, which adds no note
            assert obs.got(NOTE, later) >= 1
    # A further start sends nothing again.
    obs.kill()
    obs.start()
    time.sleep(3)
    for marker in markers[1:] if kind == "busy" else markers:
        assert obs.got(marker, obs.process.pid) == 0, marker


def test_bad_pending_voice_uses_saved_update_once(obs):
    obs.start()
    update = obs.say(None, **VOICE)
    pending = obs.work / "state" / "telegram-voice" / str(CHAT) / "100" / "pending.json"
    obs.until(lambda: pending.exists() and obs.confirmed(update), "transcribing")
    obs.kill()
    pending.write_text("{")
    (obs.work / "voice-ready").touch()
    obs.start()
    obs.until(lambda: obs.state_of(update) == "done", "the saved voice reached its agent")
    assert obs.got("media 100") == 1
    assert not pending.exists()


@pytest.mark.parametrize("kind", KINDS)
def test_kill_after_stop_starts_no_agent(obs, kind):
    obs.start()
    updates, markers = _on_the_way(obs, kind)
    obs.until(lambda: obs.confirmed(updates[-1]), "Telegram may forget it")
    stop = obs.say("/stop")
    obs.until(lambda: obs.confirmed(stop) and obs.state_of(stop) == "done", "stop carried out")
    first = obs.process.pid
    obs.kill()
    (obs.work / "voice-ready").touch()
    obs.start()
    time.sleep(5)
    later = obs.process.pid
    assert obs.received(later) == [], "a stopped message started an agent"
    obs.say("M-NEXT")
    obs.until(lambda: obs.got("M-NEXT", later) == 1, "the next message is delivered")
    held = [m for m in markers if m != "SLOW first"]
    obs.until(lambda: all(obs.got(m, later) or obs.got(m, first) for m in held), "the held ones go with it")


def test_stop_that_was_saved_but_not_carried_out_comes_first(obs):
    """Telegram got its confirmation, the /stop handler never ran."""
    obs.start()
    text = obs.say("M-TEXT")
    obs.until(lambda: obs.confirmed(text), "saved")
    obs.kill()
    # The /stop goes into the table as getUpdates would put it, then OBS starts.
    from obs_agent.update_table import UpdateTable

    obs.say("/stop")
    raw = json.loads((obs.work / "feed" / "11.json").read_text())
    UpdateTable(obs.work / "home" / ".claude" / "projects" / "door.db", "111").put([raw])
    obs.start()
    time.sleep(4)
    assert obs.received() == []
    assert obs.state_of(11) == "done"
    assert obs.state_of(text) == "stopped"
    obs.say("M-NEXT")
    obs.until(lambda: obs.got("M-NEXT") == 1 and obs.got("M-TEXT") == 1, "held text goes with the next")


def test_answered_message_is_not_sent_again(obs):
    obs.start()
    update = obs.say("M-DONE")
    obs.until(lambda: obs.state_of(update) == "done", "turn ended")
    edit = obs.say("M-DONE edited", edited=True, number=100)
    obs.until(lambda: obs.state_of(edit) == "done", "edit dealt with at once")
    obs.kill()
    obs.start()
    time.sleep(3)
    assert obs.got("M-DONE") == 1


def test_redelivery_of_an_unconfirmed_update_is_handled_once(obs):
    obs.start()
    update = obs.say("M-AGAIN")
    obs.until(lambda: obs.confirmed(update), "saved")
    obs.kill()
    (obs.work / "confirmed").write_text("0")  # Telegram never heard the confirmation
    obs.start()
    obs.until(lambda: obs.state_of(update) == "done", "delivered")
    time.sleep(3)
    assert obs.got("M-AGAIN") == 1


def test_commands_are_not_run_again(obs):
    obs.start()
    update = obs.say("/session")
    obs.until(lambda: obs.sent("agent") >= 1 and obs.state_of(update) == "done", "command ran")
    obs.kill()
    before = (obs.work / "sent.jsonl").read_text().count("\n")
    (obs.work / "confirmed").write_text("0")
    obs.start()
    time.sleep(3)
    assert (obs.work / "sent.jsonl").read_text().count("\n") == before


def test_a_message_that_crashes_obs_is_given_up_after_three_resends(obs):
    # With no snapshot writer a first turn stays the table's; with one, resume's own limit applies.
    no_snapshot = {"CRASH_ON": "M-BOOM", "OBS_CRASH_RESUME_SNAPSHOT_SECONDS": "0"}
    obs.start(**no_snapshot)
    update = obs.say("M-BOOM")
    for _ in range(4):
        obs.until(lambda: obs.process.poll() is not None, "it crashes OBS")
        obs.start(**no_snapshot)
    obs.until(lambda: obs.state_of(update) == "done", "given up")
    obs.until(lambda: obs.sent("given up") == 1, "Daniel is told which")
    time.sleep(3)
    assert obs.process.poll() is None


def test_planned_restart_sends_nothing_twice(obs):
    obs.start()
    busy = obs.say("SLOW first")
    obs.until(lambda: obs.got("SLOW first") == 1, "busy")
    queued = obs.say("M-QUEUED")
    obs.until(lambda: obs.confirmed(queued), "queued")
    time.sleep(2)
    obs.process.send_signal(signal.SIGUSR1)
    obs.until(lambda: obs.process.poll() is not None, "planned restart")
    assert obs.state_of(busy) == "done"
    obs.start()
    later = obs.process.pid
    obs.until(lambda: obs.got("M-QUEUED", later) == 1, "the marker brings it back")
    time.sleep(3)
    assert obs.got("M-QUEUED") == 1
    assert obs.got(NOTE) == 0


def test_planned_restart_keeps_what_the_marker_does_not_hold(obs):
    """A message still being transcribed or buffered is not in the marker."""
    obs.start()
    update = obs.say("M-BUFFERED")
    obs.until(lambda: obs.confirmed(update), "saved")
    obs.process.send_signal(signal.SIGUSR1)
    obs.until(lambda: obs.process.poll() is not None, "planned restart")
    obs.start()
    obs.until(lambda: obs.got("M-BUFFERED") >= 1, "reaches its agent")
    assert obs.got("M-BUFFERED") == 1


def test_parts_from_before_and_after_a_stop_stay_apart(obs):
    obs.start()
    before = obs.say("M-BEFORE")
    obs.say("/stop")
    obs.say("M-AFTER")
    obs.until(lambda: obs.got("M-AFTER") == 1, "the later message starts a turn")
    time.sleep(3)
    assert obs.got("M-BEFORE") <= 1
    assert not any("M-BEFORE\n\nM-AFTER" in text for text in obs.received())
    obs.until(lambda: obs.got("M-BEFORE") == 1, "the earlier one goes with it or the next")
    assert obs.state_of(before) == "done"


def test_clearing_a_topic_drops_what_waits(obs):
    obs.start()
    obs.say("SLOW first")
    obs.until(lambda: obs.got("SLOW first") == 1, "busy")
    queued = obs.say("M-CLEARED")
    time.sleep(2)
    obs.say("/stop")
    time.sleep(1)
    obs.say("/clear")
    obs.until(lambda: obs.state_of(queued) == "done", "what waited is dealt with")
    obs.kill()
    obs.start()
    time.sleep(3)
    assert obs.got("M-CLEARED") == 0


def test_queued_input_the_snapshot_brings_back_is_not_sent_twice(obs):
    obs.start(OBS_CRASH_RESUME_SNAPSHOT_SECONDS="0.5")
    obs.say("SLOW first")
    obs.until(lambda: obs.got("SLOW first") == 1, "busy")
    obs.say("M-QUEUED")
    snapshot = obs.work / "state" / "crash-resume.json"
    obs.until(lambda: snapshot.exists() and "M-QUEUED" in snapshot.read_text(), "in the snapshot")
    obs.kill()
    obs.start()
    obs.until(lambda: obs.got("M-QUEUED", obs.process.pid) >= 1, "brought back")
    time.sleep(3)
    assert obs.got("M-QUEUED") == 1


def _db(obs) -> Path:
    return obs.work / "home" / ".claude" / "projects" / "door.db"


def _saved_but_unrun(obs, text: str) -> int:
    """A message on disk and confirmed, with no handler run: a kill right after the write."""
    from obs_agent.update_table import UpdateTable

    obs.start()
    time.sleep(0.5)
    obs.kill()
    update = obs.say(text)
    UpdateTable(_db(obs), "111").put([json.loads((obs.work / "feed" / f"{update}.json").read_text())])
    (obs.work / "confirmed").write_text(str(update + 1))
    return update


def test_a_command_saved_but_not_run_is_named_not_run(obs):
    update = _saved_but_unrun(obs, "/session")
    obs.start()
    obs.until(lambda: obs.sent("carry out /session") >= 1, "Daniel is told which")
    time.sleep(2)
    assert obs.state_of(update) == "done"
    assert obs.received() == []


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL, signal.SIGUSR1])
def test_a_begun_turn_is_never_sent_again_by_the_table(obs, how):
    obs.start()
    update = obs.say("SLOW first")
    obs.until(lambda: obs.state_of(update) == "done", "done once the turn began")
    obs.process.send_signal(how)
    obs.until(lambda: obs.process.poll() is not None, "gone")
    (obs.work / "shutdown-sentinel").touch()
    obs.start()
    time.sleep(3)
    assert obs.got(NOTE, obs.process.pid) == 0, "the table sent a begun turn again"


def test_stop_and_the_next_message_in_one_batch(obs):
    obs.say("M-BEFORE")
    obs.say("/stop")
    obs.say("M-AFTER")
    obs.start()
    obs.until(lambda: obs.got("M-AFTER") == 1, "the later message starts a turn")


def _deleted(path: Path) -> None:
    path.unlink()


def _replaced(path: Path) -> None:
    from obs_agent.update_table import UpdateTable

    path.rename(path.with_name("door.db.damaged-x"))  # what the binary's put_aside does
    UpdateTable(path, "111").close()


def _damaged(path: Path) -> None:
    with path.open("r+b") as stream:
        stream.write(b"garbage!" * 2000)


def _unreadable(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _full(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TRIGGER full BEFORE INSERT ON telegram "
                     "BEGIN SELECT RAISE(FAIL, 'database or disk is full'); END")


@pytest.mark.parametrize("harm", [_deleted, _replaced, _damaged, _unreadable, _full])
def test_obs_keeps_receiving_when_the_table_is_harmed_while_it_runs(obs, harm):
    (obs.work / "alert-routes.json").write_text('{"trunk": {"team": "t", "agent": "alarmed"}}')
    obs.start()
    time.sleep(0.5)
    harm(_db(obs))
    obs.say("M-TEXT")
    obs.until(lambda: obs.got("M-TEXT") == 1, "handled", timeout=15)
    obs.say("/session")
    obs.until(lambda: obs.sent("agent") >= 1, "commands too", timeout=15)
    obs.until(lambda: any((obs.work / "home").rglob("alarmed.json")), "agents are told", timeout=10)
    assert obs.process.poll() is None


@pytest.mark.parametrize("harm", [_deleted, _replaced])
def test_a_new_file_saves_again(obs, harm):
    obs.start()
    time.sleep(0.5)
    harm(_db(obs))
    update = obs.say("SLOW after")
    obs.until(lambda: obs.state_of(update) == "done", "written to the file that is there now")


@pytest.mark.parametrize("how", [signal.SIGUSR1, signal.SIGKILL])
def test_a_new_chats_first_message_is_not_doubled_while_its_turn_starts(obs, how):
    obs.start(SLOW_START="1", OBS_CRASH_RESUME_SNAPSHOT_SECONDS="60")
    update = obs.say("M-FIRST")
    obs.until(lambda: obs.state_of(update) == "done", "start written down")
    assert obs.received() == []
    obs.process.send_signal(how)
    obs.until(lambda: obs.process.poll() is not None, "gone")
    obs.start()
    obs.until(lambda: obs.got("M-FIRST") >= 1, "resume brings it")
    time.sleep(3)
    assert obs.got("M-FIRST") == 1


def test_a_message_answered_with_an_error_does_not_come_back(obs):
    obs.start(OBS_CRASH_RESUME_SNAPSHOT_SECONDS="0")  # so only the error marks it
    obs.say("M-SETUP")
    obs.until(lambda: obs.got("M-SETUP") == 1, "a turn")
    update = obs.say("M-FAILS")
    obs.until(lambda: obs.state_of(update) == "done", "answered with the error")
    obs.kill()
    obs.start(OBS_CRASH_RESUME_SNAPSHOT_SECONDS="0")
    time.sleep(3)
    assert obs.got("M-FAILS") == 0


@pytest.mark.parametrize("kind", ["text", "voice"])
def test_watch_does_not_create_an_extra_first_turn_replay(obs, kind):
    (obs.work / "mode").write_text("watch")
    (obs.work / "voice-ready").touch()
    obs.start(OBS_CRASH_RESUME_SNAPSHOT_SECONDS="60")
    snapshot = obs.work / "state" / "crash-resume.json"
    obs.until(snapshot.exists, "the ordinary startup snapshot")
    if kind == "voice":
        update = obs.say(caption="SLOW FIRST", **VOICE)
    else:
        update = obs.say("SLOW FIRST")
    obs.until(lambda: obs.got("SLOW FIRST") and obs.state_of(update) == "done", "accepted")
    obs.kill()
    assert "SLOW FIRST" not in snapshot.read_text()
    (obs.work / "release").touch()
    obs.start()
    obs.say("M-NEXT")
    obs.until(lambda: obs.got("M-NEXT"), "next input")
    assert obs.got("SLOW FIRST") == 1


@pytest.mark.parametrize("mode", [None, "watch\n"])
def test_watch_mode_names_what_it_would_deliver_and_delivers_nothing(obs, mode):
    (obs.work / "mode").unlink()
    if mode:
        (obs.work / "mode").write_text(mode)
    (obs.work / "alert-routes.json").write_text('{"trunk": {"team": "t", "agent": "alarmed"}}')
    obs.start()
    update = obs.say("M-SECRET")
    # Watch writes are not on the confirmation path. Kill after this observation.
    obs.until(lambda: obs.confirmed(update) and obs.state_of(update) == "new", "saved")
    obs.kill()
    obs.start()
    obs.until(lambda: any((obs.work / "home").rglob("alarmed.json")), "trunk is told")
    time.sleep(3)
    assert obs.received() == [] and obs.state_of(update) == "done"
    alert = next((obs.work / "home").rglob("alarmed.json")).read_text()
    assert "message_id=100" in alert and "M-SECRET" not in alert
    assert "would have delivered" in (obs.work / "obs.log").read_text()
