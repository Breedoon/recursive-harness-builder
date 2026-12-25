"""obs-145: one real OBS Telegram runtime for kill tests, with a fake Bot API and agent.

Real: python-telegram-bot polling and dispatch, the handlers, buffers, queues,
snapshots and the update table. Fake: the HTTP layer (``feed/`` holds what
Telegram has, ``confirmed`` what it may forget), voice and media
normalization, and the runner, which appends what an agent is given to
``received.jsonl``. Run as: python obs145_kill_driver.py <workdir>
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

WORK = Path(sys.argv[1])
CHAT = -100123

from telegram.request import HTTPXRequest  # noqa: E402

import obs_agent.telegram as tg  # noqa: E402
from obs_agent import telegram_ingest  # noqa: E402
from obs_agent.config import OBSConfig  # noqa: E402
from obs_agent.queueing import first_routing_group  # noqa: E402
from obs_agent.runner import DoneEvent, TextEvent, TurnEndEvent  # noqa: E402
from obs_agent.session import SessionManager  # noqa: E402


def log(name: str, **row) -> None:
    with (WORK / name).open("a") as stream:
        stream.write(json.dumps({"pid": os.getpid(), **row}) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


async def do_request(self, url, method, request_data=None, *args, **kwargs):
    name = url.rsplit("/", 1)[-1]
    params = dict(request_data.parameters) if request_data is not None else {}
    if "/file/bot" in url:
        return 200, b"x"
    result = True
    if name == "getMe":
        result = {"id": 111, "is_bot": True, "first_name": "obs", "username": "obs_bot"}
    elif name == "getUpdates":
        offset = int(params.get("offset") or 0)
        confirmed = WORK / "confirmed"
        offset = max(offset, int(confirmed.read_text()) if confirmed.exists() else 0)
        confirmed.write_text(str(offset))
        result = [json.loads(p.read_text()) for p in sorted((WORK / "feed").glob("*.json"))
                  if int(p.stem) >= offset]
        if not result:
            await asyncio.sleep(0.1)
    elif name in {"sendMessage", "editMessageText"}:
        number = 500000 + int(time.time() * 1000) % 100000000
        log("sent.jsonl", text=str(params.get("text", ""))[:300])
        result = {"message_id": number, "date": int(time.time()), "text": "x",
                  "chat": {"id": CHAT, "type": "supergroup", "is_forum": True}}
        if params.get("message_thread_id"):
            result.update(message_thread_id=int(params["message_thread_id"]), is_topic_message=True)
    elif name == "getMyCommands":
        result = []
    return 200, json.dumps({"ok": True, "result": result}).encode()


class Runner:
    def __init__(self, session_manager, hook_state, config, pending_messages=None, **kwargs):
        self.hook = hook_state
        self.pending = list(pending_messages or [])

    @property
    def remaining_pending(self):
        return self.pending

    def give(self, texts, items):
        log("received.jsonl", texts=texts)
        self.on_accepted(items)

    async def run(self, user_message):
        batch, _ = first_routing_group(self.pending)
        texts = [item.text for item in batch] + [user_message]
        if os.environ.get("CRASH_ON") and os.environ["CRASH_ON"] in "\n".join(texts):
            os.kill(os.getpid(), signal.SIGKILL)
        if os.environ.get("SLOW_START"):  # the CLI is still connecting
            await asyncio.sleep(3600)
        if "M-FAILS" in user_message:
            raise RuntimeError("the turn fails before the backend has it")
        self.give(texts, batch)
        del self.pending[: len(batch)]
        if "SLOW" in user_message and "crashed" not in user_message and "restart" not in user_message.split("<telegram")[0]:
            while not (WORK / "release").exists() and not self.hook.interrupt_requested:
                await asyncio.sleep(0.05)
        while not self.hook.interrupt_requested and not self.hook.message_queue.empty():
            item = self.hook.message_queue.get_nowait()
            self.give([item.text], [item])
        yield TextEvent(text="answer")
        yield TurnEndEvent()
        yield DoneEvent()


async def get_client(self):
    """The fake runner is the backend: no CLI is started."""
    return None


async def normalize_update(self, update, **kwargs):
    message = update.effective_message
    if message.voice is not None:
        while not (WORK / "voice-ready").exists():
            await asyncio.sleep(0.05)
    return telegram_ingest.NormalizedInbound(agent_text=f"media {message.caption or message.message_id}")


async def normalize_media_group(self, updates):
    captions = " ".join(u.effective_message.caption or "" for u in updates)
    return telegram_ingest.NormalizedInbound(agent_text=f"album {captions}")


async def main() -> None:
    HTTPXRequest.do_request = do_request
    tg.ConversationRunner = Runner
    SessionManager.get_client = get_client
    tg._start_orphan_cli_reaper = lambda *a, **k: None
    telegram_ingest.TelegramInboundNormalizer.normalize_update = normalize_update
    telegram_ingest.TelegramInboundNormalizer.normalize_media_group = normalize_media_group
    vault = WORK / "vault"
    (vault / ".claude").mkdir(parents=True, exist_ok=True)
    config = OBSConfig(
        vault_path=vault,
        telegram_allowed_user_ids=[1000],
        telegram_bot_token="111:test",
        telegram_state_db_path=WORK / "state" / "telegram-state.sqlite3",
        telegram_temp_root=WORK / "tmp",
        new_session_effort_level=None,
    )
    (WORK / "ready").write_text(str(os.getpid()))
    await tg._run_telegram_bot_once(config)


if __name__ == "__main__":
    asyncio.run(main())
