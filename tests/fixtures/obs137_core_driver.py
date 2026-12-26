"""obs-137.8: the runtime of obs145_kill_driver.py with an agent on the new core instead of a fake runner.

Real besides what's real there: the core's process, its database, the runner and the outbox.
Run as: python obs137_core_driver.py <workdir>, with CORE_BIN (the binary) and OBS_CORE_ADDRESS (the model).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

# A private run must never bind the live control socket or consume the live stop marker.
os.environ['OBS_CONTROL_DISABLE'] = '1'
os.environ['OBS_CONTROL_DIR'] = str(Path(sys.argv[1]).resolve() / 'control')
os.environ['OBS_SHUTDOWN_SENTINEL'] = str(Path(sys.argv[1]).resolve() / 'shutdown-sentinel')
sys.path.insert(0, str(Path(__file__).parent))

import obs145_kill_driver as driver  # noqa: E402

from obs_agent import core_runner, telegram_outbox, update_table  # noqa: E402
from obs_agent.config import OBSConfig  # noqa: E402
from obs_agent.session import SessionManager  # noqa: E402

tg, WORK = driver.tg, driver.WORK


_log, _request = driver.log, driver.do_request
driver.log = lambda name, **row: _log(name, at=round(time.time(), 2), **row)


async def do_request(self, url, method, request_data=None, *args, **kwargs):
    """Topics for children too, and what's sent with its topic."""
    params = dict(request_data.parameters) if request_data is not None else {}
    if url.endswith("/createForumTopic"):
        await asyncio.sleep(float(os.environ.get("SLOW_TOPICS", 0)))
        driver.log("topics.jsonl", title=params.get("name"))
        number = 1000 + len((WORK / "topics.jsonl").read_text().splitlines())
        return 200, json.dumps({"ok": True, "result": {
            "message_thread_id": number, "name": params.get("name"), "icon_color": 1}}).encode()
    if url.endswith("/sendMessage"):
        driver.log("told.jsonl", topic=int(params.get("message_thread_id") or 0), text=str(params.get("text", "")))
    return await _request(self, url, method, request_data, *args, **kwargs)


def quick(module) -> None:
    """Telegram's waiting time between two messages of a chat isn't what's tested."""
    module.max = lambda *a, **k: 0.02 if a[1:] in ((3.01,), (1.01,)) else max(*a, **k)


async def _nothing(*a, **k) -> None:
    pass


async def main() -> None:
    quick(telegram_outbox)
    logging.basicConfig(level=os.environ.get("CORE_LOG", "WARNING"), format="%(asctime)s %(message)s")
    driver.HTTPXRequest.do_request = do_request
    SessionManager._apply_cli_runtime = lambda self, options, **k: setattr(options, "cli_path", os.environ["CORE_BIN"])

    def fixture_core(sessions):
        from obs_agent import cli_runtime
        if not sessions.session_id:
            # The real selector records the choice as soon as the first
            # session id is assigned. Recovery consults that record.
            sessions._pending_cli_runtime = cli_runtime.Selection(
                'review', os.environ['CORE_BIN'], True, 'private pinned selection', 'core:draw')
        return os.environ['CORE_BIN']

    core_runner.core_of = fixture_core
    core_runner._known_core = lambda: os.environ["CORE_BIN"]
    start = core_runner.start

    async def counted_start(*args, **kwargs):
        driver.log("starts.jsonl")
        return await start(*args, **kwargs)

    core_runner.start = counted_start
    update_table.MAX_TRIES = 100  # OBS is killed many times within seconds here
    tg.TelegramBot._maybe_finalize_joined_allowed_user = _nothing
    tg._start_orphan_cli_reaper = lambda *a, **k: None
    if os.environ.get("CUT_AFTER_RECORDED_STOP"):
        record = tg.TelegramBot.record_updates

        def record_then_cut(self, updates):
            record(self, updates)
            if any(row.get("message", {}).get("text") == "/stop" for row in updates):
                os.kill(os.getpid(), 9)

        tg.TelegramBot.record_updates = record_then_cut
    if os.environ.get("PAUSE_INBOUND"):
        handle = tg.TelegramBot.handle_message

        async def hold_message(self, update, context):
            if update.effective_message.text == "M2 before storage":
                await asyncio.Event().wait()
            return await handle(self, update, context)

        tg.TelegramBot.handle_message = hold_message
    if os.environ.get("HOLD_SECOND_STOP"):
        interrupt = tg.TelegramBot._request_route_interrupt

        async def hold_interrupt(self, state, **kwargs):
            (WORK / "between-stops").touch()
            while not (WORK / "release-stop").exists():
                await asyncio.sleep(0.02)
            return await interrupt(self, state, **kwargs)

        tg.TelegramBot._request_route_interrupt = hold_interrupt
    driver.telegram_ingest.TelegramInboundNormalizer.normalize_update = driver.normalize_update
    driver.telegram_ingest.TelegramInboundNormalizer.normalize_media_group = driver.normalize_media_group
    vault = WORK / "vault"
    (vault / ".claude").mkdir(parents=True, exist_ok=True)
    (vault / "CLAUDE.md").write_text("A vault for tests.\n")
    config = OBSConfig(
        vault_path=vault, model="opus", telegram_allowed_user_ids=[1000], telegram_bot_token="111:test",
        telegram_state_db_path=WORK / "state" / "telegram-state.sqlite3", telegram_temp_root=WORK / "tmp",
        new_session_effort_level=None,
    )
    (WORK / "ready").write_text(str(os.getpid()))
    await tg._run_telegram_bot_once(config)


if __name__ == "__main__":
    asyncio.run(main())
