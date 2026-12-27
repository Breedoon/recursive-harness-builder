"""Turns of an agent on the new core (obs-137.8).

``ConversationRunner`` is for today's binary. An agent on the core gets this one: it leaves messages in
the door's database, starts the process if none runs, and gives the rows of the conversation file as the
same events. A turn is over when the database says that its messages are. Nothing here guesses, repeats a
prompt or asks an agent to go on: the core goes on where the file ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

from obs_agent import core_door, core_rollout, update_table
from obs_agent.prompt import build_entry_file_context_message
from obs_agent.core_door import Door, DoorClosed, Message, message_id
from obs_agent.events import StatusEvent, summarize_tool_use
from obs_agent.queueing import QueuedMessage, coerce_queued_message, first_routing_group, queued_texts
from obs_agent.runner import DoneEvent, ResponseEndEvent, TextEvent, TurnEndEvent, _drain_queue

if TYPE_CHECKING:
    from obs_agent.session import SessionManager

logger = logging.getLogger("obs_agent.core_runner")

LOOK_SECONDS = 0.1
MOST_STARTS = 4  # in a row without a new row; then Daniel sees why

_doors: dict[Path, Door] = {}


def door() -> Door:
    home = core_door._projects_root(None)
    if home not in _doors:
        _doors[home] = Door(home)
    return _doors[home]


def core_of(sessions: SessionManager) -> str | None:
    """The binary of the core, if this run is on it. A conversation that is stays there until somebody takes
    it back (``back_to_today``), whatever the canary file says: its messages are in the door's database."""
    from obs_agent import cli_runtime

    state_db = sessions.config.telegram_state_db_path
    canary = cli_runtime.load_canary(cli_runtime.canary_path(state_db))
    record = cli_runtime.get_record(cli_runtime.runtime_db_path(state_db), sessions.session_id)
    had = record.cli_path if record and core_door.is_core_binary(record.cli_path) else None
    sessions.core_compare = False
    sessions.core_assignment = None
    sessions._pending_cli_runtime = None
    if not record and sessions.session_id:
        path = Door.path_of(sessions.config.vault_path, sessions.session_id)
        if core_door.is_core_file(door().home / path) and door().exists() and door().agent(path):
            core_rollout.alarm(core_rollout.database(state_db), 'missing runtime record for an owned conversation',
                               sessions.session_id)
            raise DoorClosed('missing runtime record; the door still owns this conversation')
    if had and sessions.session_id and door().exists() and door().withdrawn(sessions.session_id):
        # A crash can separate the door's decision from the runtime projection.
        back_to_today(sessions.session_id, state_db, cwd=sessions.config.vault_path, automatic=True)
        sessions.core = None
        return None
    managed = bool(record and (record.assignment or '').startswith('core:'))
    if managed or (canary.core is not None and not had):
        chosen = core_rollout.choose(sessions, canary, record)
        if chosen is not core_rollout.WITHDRAW:
            sessions.core = chosen
            return chosen
        sessions.core = None
        # A stopped message goes in with the next input. Do not lose it by
        # taking the door away; defer withdrawal until the next quiet boundary.
        try:
            if alive(sessions):
                raise DoorClosed('the previous run is still ending')
            back_to_today(sessions.session_id, state_db, cwd=sessions.config.vault_path, automatic=True, pin=canary)
        except DoorClosed as exc:
            logger.info('Core withdrawal deferred: %s', exc)
            sessions.core = core_rollout.choose(sessions, canary, record, draining=True)
        return sessions.core
    sessions.core = had if had and os.access(had, os.X_OK) else None
    if core_door.is_core_binary(canary.cli_path) or had and not sessions.core:
        path = sessions._build_options(only_looks=True).cli_path
        if core_door.is_core_binary(path):
            sessions.core = str(path)
    return sessions.core


def as_message(item: QueuedMessage, chat: int | None, *, timer: str | None = None, spare: str = "") -> Message:
    if item.telegram_message_id is not None and item.is_human:
        id = message_id("telegram", chat, item.telegram_message_id)
        sender = {"person": "Telegram", "message": str(item.telegram_message_id)}
    elif item.callback_id:
        id, sender = message_id("callback", item.callback_id), {"obs": "a child's task"}
    elif item.inbox_key:
        id, sender = message_id("inbox", *item.inbox_key), {"obs": f"{item.inbox_key[1]}'s inbox"}
        if item.teammate:
            sender.update(team=item.teammate[0], agent=item.teammate[1])
    else:
        id = message_id("obs", spare or os.urandom(16).hex())
        sender = {"person": "Telegram"} if item.direct_human else {"timer": timer} if timer else {"obs": "a notice"}
    return Message(id=id, text=item.text, sender=sender)


def _bot_id(sessions: SessionManager) -> str:
    token = getattr(sessions.config, 'telegram_primary_bot_token', None) or sessions.config.telegram_bot_token
    return str(token or '').split(':', 1)[0] or 'bot'


def _updates_done(sessions: SessionManager, taken: list[tuple[int | None, QueuedMessage]]):
    """Telegram's updates of these messages, by chat, are dealt with in the step that leaves them."""
    bot = _bot_id(sessions)

    def also(db: Any) -> None:
        for chat, item in taken:
            if chat is not None and item.telegram_message_id is not None:
                update_table.mark_done(db, bot, chat, [item.telegram_message_id], "in_door")

    return also


def _known_core() -> str | None:
    from obs_agent import cli_runtime

    paths = [p for p in cli_runtime.known_cli_paths() if core_door.is_core_binary(p) and os.access(p, os.X_OK)]
    current = cli_runtime.load_canary(cli_runtime.canary_path()).cli_path
    return current if current in paths else max(paths, key=os.path.getmtime, default=None)


def knows(sessions: SessionManager) -> bool:
    """Whether the door has this agent's messages, also if its file has no word yet."""
    if not sessions.session_id or not door().exists():
        return False
    agent = door().agent(Door.path_of(sessions.config.vault_path, sessions.session_id))
    return agent is not None and door().has_messages(agent)


def begins(seconds: float | None, keep: set[str | None]) -> None:
    """Once when OBS starts: old turns are stopped, and somebody watches the times of the agents that
    aren't OBS's."""
    core = check()
    old = door().stop_old(seconds, keep)
    if old:
        logger.warning("[core] stopped turns from before the restart that were too old: %s", old)
    subprocess.Popen([core, "wake", str(door().home)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def check() -> str:
    core = _known_core()
    if not core:
        raise DoorClosed("no installed core to check this door")
    door().check(core)
    return core


def nothing_resumes() -> None:
    """OBS goes down and nothing is to go on at its next start."""
    try:
        if door().exists():
            door().stop_old(None, set())
    except DoorClosed:
        logger.exception("[core] turns couldn't be stopped before the restart")


def back_to_today(session: str, state_db: Path | None = None, *, cwd: Path | None = None,
                  automatic: bool = False, pin=None) -> list[str]:
    """Withdraw at the current leaf. A fork before its first turn has no door row yet."""
    from obs_agent import cli_runtime

    db = cli_runtime.runtime_db_path(state_db)
    record = cli_runtime.get_record(db, session)
    if record is None or not core_door.is_core_binary(record.cli_path):
        raise DoorClosed(f"{session} isn't on the core")
    if cwd is None:
        from obs_agent.config import OBSConfig
        cwd = OBSConfig().vault_path
    path = Door.path_of(cwd, session)
    if not door().exists():
        door().make(record.cli_path)
    # Use the same validated snapshot for withdrawal and the return binary.
    # If replaying a committed withdrawal, wait for a valid return target.
    canary = pin or cli_runtime.load_canary(cli_runtime.canary_path(state_db))
    old = canary.cli_path if canary.state == 'valid' and not core_door.is_core_binary(canary.cli_path) else None
    if not old and (record.assignment or '').startswith('core:'):
        core_rollout.alarm(core_rollout.database(state_db), 'return pin unavailable', session, stop=False)
        raise DoorClosed('return pin unavailable; input retained')
    try:
        unread = door().give_up(None, drained=automatic, path=path)
    except core_door.ShellPending:
        # Never signal by PID here. The core must first claim ownership and
        # check the boot, lifetime barrier and per-command identity itself.
        try:
            rc = subprocess.run([record.cli_path, 'reconcile-shell', str(door().home / path)],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DoorClosed('shell recovery unavailable; deferring withdrawal') from exc
        if rc == 3:
            core_rollout.alarm(core_rollout.database(state_db), 'shell cleanup uncertain', session, stop=False)
        elif rc:
            raise DoorClosed('shell recovery busy; deferring withdrawal')
        unread = door().give_up(None, drained=automatic, path=path)
    runtime = cli_runtime.runtime_id_for_path(old, db_path=db) if old else cli_runtime.BUNDLED_RUNTIME
    cli_runtime.put_record(db, session, runtime, old, reason='taken back from the core',
                           assignment='percentage' if old else 'unselected', percentage=canary.percentage)
    if automatic:
        saved = cli_runtime.get_record(db, session)
        if not saved or saved.cli_path != old:
            core_rollout.alarm(core_rollout.database(state_db), 'return to previous program not recorded', session)
            raise DoorClosed('cannot confirm runtime withdrawal; input retained')
    return unread


def change_effort(sessions: SessionManager, effort: str) -> None:
    """Use the door's continuation protocol, keeping the full context budget."""
    import json
    import uuid
    from obs_agent import cli_runtime
    from obs_agent.config import resolve_model_context

    db = cli_runtime.runtime_db_path(sessions.config.telegram_state_db_path)
    record = cli_runtime.get_record(db, sessions.session_id)
    if not record or not (record.assignment or '').startswith('core:'):
        return
    try:
        agent = door().agent(Door.path_of(sessions.config.vault_path, sessions.session_id))
        # The door compares a continuation against the core's compact JSON at dispatch.
        wish = json.dumps({'wish': str(uuid.uuid4()), 'effort': effort,
                           'stretch': resolve_model_context(sessions.effective_model).context_tokens},
                          separators=(',', ':'))
        changed = door().step(lambda d: d.execute(
            "UPDATE agent SET go_on=? WHERE id=? AND go_on IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM message WHERE agent=? AND state <> 'over')", (wish, agent, agent)).rowcount)
        if not changed:
            raise ValueError('effort unchanged: finish the pending checkpoint or turn first')
    except DoorClosed as exc:
        raise ValueError('effort unchanged: the core door is unavailable') from exc


async def launches(sessions: SessionManager) -> tuple[str, str | None] | None:
    """Which turn of an agent on the core wants to launch a child now. Refused if it was stopped."""
    if not sessions.session_id or not door().exists():
        return None
    agent = await asyncio.to_thread(door().agent, Door.path_of(sessions.config.vault_path, sessions.session_id))
    if agent is None:
        return None
    turn = agent, await asyncio.to_thread(door().turn, agent)
    await may_launch(turn)
    return turn


async def may_launch(turn: tuple[str, str | None] | None) -> None:
    """A stop holds for everything its turn has set off, however late it comes."""
    if turn is not None:
        await asyncio.to_thread(door().step, lambda db: None, write=False, caller=turn)


def _stop_targets(states: list[Any]) -> tuple[list[tuple[Any, str]], list[Any]]:
    ours, others = [], []
    if not door().exists():
        return ours, states
    for state in states:
        session = state.session_id
        agent = door().agent(Door.path_of(state.session_manager.config.vault_path, session)) if session else None
        if agent is not None:
            ours.append((state, agent))
        else:
            others.append(state)
    return ours, others


def stop_saved(states: list[Any], once) -> set[Any]:
    """Before any resume can run, stop the core too; identify routes already stopped by this command."""
    ours, _ = _stop_targets(states)
    if ours and not door().stop([agent for _, agent in ours], {"person": "Telegram"}, once=once):
        return {state.route for state, _ in ours}
    return set()


async def stop(states: list[Any], by: str = "Telegram", *, once=None) -> list[Any]:
    """Stops these routes' agents in one step. Gives back those that aren't on the core."""
    ours, others = await asyncio.to_thread(_stop_targets, states)
    if once is not None:
        # The poll row owns the cut, including messages whose session was
        # unknown then. Never sweep a queue populated after that position.
        if ours:
            await asyncio.to_thread(door().stop, [agent for _, agent in ours], {'person': by}, once=once)
        return [s for s in others if not getattr(getattr(s, 'active_runner', None), 'core', False)]
    if not ours:
        return others
    first, taken, kept = {}, [], []
    for state, agent in ours:
        # What OBS still had came before the stop.
        queue = list(state.pending_messages) + _drain_queue(state.hook_state.message_queue)
        state.pending_messages = []
        items = [coerce_queued_message(m) for m in queue]
        kept.append((state, items))
        first[agent] = [as_message(m, state.route.chat_id) for m in items]
        taken += [(state.route.chat_id, m) for m in items]
    applied = False
    try:
        applied = await asyncio.to_thread(door().stop, [agent for _, agent in ours], {"person": by}, first,
                                          _updates_done(states[0].session_manager, taken), once=once)
    finally:
        if not applied:
            for state, items in kept:
                state.pending_messages = [*items, *state.pending_messages]
    return others


class CoreRunner:
    """The same face as ConversationRunner."""

    core = True

    def __init__(self, session_manager: SessionManager, hook_state: Any, *, core: str, chat: int | None,
                 pending_messages: list[QueuedMessage | str] | None = None, trigger: QueuedMessage | None = None,
                 timer: str | None = None, source_id: str | None = None, topic: int | None = None,
                 owner: str | None = None, launcher: tuple[str, str] | None = None) -> None:
        self._launcher = launcher
        self._owner = owner
        self._route = (_bot_id(session_manager), chat, topic or 0) if chat is not None else None
        self._source_id = source_id
        self._sessions = session_manager
        self._selection = getattr(session_manager, '_pending_cli_runtime', None)
        self._hooks = hook_state
        self._core = core
        self._chat = chat
        self._pending = [coerce_queued_message(m) for m in pending_messages or []]
        self._trigger = trigger
        self._timer = timer
        # A first-turn snapshot must carry the typed source, not a second,
        # unkeyed copy of its text under the recovery notice's message id.
        self.has_source = bool(timer or (not source_id and trigger and (trigger.telegram_message_id or 0) > 0))
        if self.has_source and trigger and not any(item is trigger for item in self._pending):
            self._pending.append(trigger)
        self._items: dict[str, QueuedMessage] = {}
        self.telegram_ids: dict[str, int] = {}
        self._accepted: set[str] = set()
        self._spare: dict[int, str] = {}  # for messages without a source, the same when they're put again
        self._own: str | None = None
        self._agent = ""
        self._first: str | None = None
        self._said: asyncio.Queue[str] = asyncio.Queue()  # what the process says that isn't in the file
        self._starts = 0
        self._progress = time.monotonic()
        self._seq = 0
        self.again = False  # a run that OBS's restart cut off
        self.note = ""  # goes in front of the first message if there's no text of its own

    @property
    def remaining_pending(self) -> list[QueuedMessage]:
        # Timers and task generations have their own durable source. The
        # transient decorated prompt is not a second, anonymous queue entry.
        if self._source_id:
            return [item for item in self._pending if item is not self._trigger]
        return self._pending

    async def _warn(self, reason):
        await core_rollout.warning(self._sessions.config.telegram_state_db_path, reason, self._sessions.session_id)

    async def prepare(self, waiting=None) -> None:
        """Knows the agent before anything else: a new one gets its id here."""
        notified = False
        while True:
            try:
                return await self._prepare()
            except DoorClosed as exc:
                if self._hooks.interrupt_requested:
                    raise
                if not notified:
                    logger.warning("[core] waiting session=%s: %s", self._sessions.session_id, exc)
                    await self._warn('core preparation waiting')
                    if waiting:
                        await waiting(f'waiting: {exc}')
                    notified = True
                await asyncio.sleep(2)

    async def _prepare(self) -> None:
        sessions, cwd = self._sessions, self._sessions.config.vault_path
        if not door().exists():
            await asyncio.to_thread(door().make, self._core)
        if not sessions.session_id:
            sessions.set_session_id(message_id("session", os.urandom(16).hex()))
        if getattr(sessions, 'core_assignment', None):
            from obs_agent import cli_runtime
            db = cli_runtime.runtime_db_path(sessions.config.telegram_state_db_path)
            record = await asyncio.to_thread(cli_runtime.get_record, db, sessions.session_id)
            if not record and self._selection and self._selection.cli_path == self._core:
                # A fresh allocation is private until the first transfer. Retry
                # its original draw rather than assigning a different binary.
                await asyncio.to_thread(cli_runtime.put_selection, db, sessions.session_id, self._selection)
                record = await asyncio.to_thread(cli_runtime.get_record, db, sessions.session_id)
            if not record or record.cli_path != self._core or record.assignment != sessions.core_assignment:
                raise DoorClosed('core assignment not durable; retaining input until the record can be verified')
        path = Door.path_of(cwd, sessions.session_id)
        file = door().home / path
        if file.exists() and not core_door.is_core_file(file):
            path = await asyncio.to_thread(self._take_over, file)
            sessions.set_session_id(Path(path).stem)
        known = await asyncio.to_thread(door().agent, path)
        self._agent = known or Path(path).stem
        self._new_path = path
        self._caller = getattr(sessions, 'launched_by', None)
        if not file.exists() and sessions._should_inject_entry_file_context(sessions.session_id):
            self._first = build_entry_file_context_message(sessions.config)

    def _take_over(self, old: Path) -> str:
        """A conversation of today's binary becomes one of the core's: a new session, the old file stays."""
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        from obs_agent.cli_runtime import inherit_record

        async def nothing():
            return
            yield

        options = self._sessions._build_options(only_looks=True)
        flags = SubprocessCLITransport(prompt=nothing(), options=options)._build_command()[1:]
        new = old.with_name(f"{message_id('taken over', old.stem)}.jsonl")
        if not new.exists():
            done = subprocess.run([self._core, "take-over", str(old), str(new), *flags],
                                  cwd=options.cwd, env={**os.environ, **(options.env or {})},
                                  capture_output=True, text=True, timeout=300)
            if done.returncode:
                raise RuntimeError(f"the core can't take over {old.stem}: {done.stderr[-300:]}")
        inherit_record(old.stem, new.stem)
        logger.info("[core] took over session=%s as %s", old.stem, new.stem)
        return f"{old.parent.name}/{new.name}"

    # --- a run

    async def run(self, text: str) -> AsyncIterator[Any]:
        """Leaves the messages and follows the agent until nothing waits or is open. Without a text of
        its own and without messages it only follows."""
        waits = None
        while True:
            try:
                await self._leave(text)
                break
            except DoorClosed as exc:
                if self._hooks.interrupt_requested:
                    # The pending batch still owns the trigger and the queue.
                    yield ResponseEndEvent()
                    yield DoneEvent()
                    return
                if waits != str(exc):
                    waits = str(exc)
                    await self._warn('core input transfer waiting')
                    yield StatusEvent("status", f"waiting: {exc}")
                await asyncio.sleep(2)
        if self._new_path and not await asyncio.to_thread(door().agent, self._new_path):
            # The snapshot preceded the transfer. Nothing to follow yet;
            # durable polling or the interrupted timer will supply the input.
            yield DoneEvent()
            return
        at: str | None = None
        to, noted, held, waits = 0, None, None, None
        late: dict[str, int] = {}
        interrupted = False
        watch = core_rollout.Watch(self._sessions) if getattr(self._sessions, 'core_assignment', None) else None
        while True:
            try:
                await self._leave()
                now = await asyncio.to_thread(door().standing, self._agent)
                if at is None:
                    at, to = now.shown_in or self._begins(now.path), now.shown_to
                    if self.again and not now.open and not now.ended:
                        async for event in self._last_answer(now.path):
                            yield event
                new = await asyncio.to_thread(core_door.read_rows, door().home, at, to)
                if new.rows:
                    self._starts, self._progress = 0, time.monotonic()
                elif now.open and (self._starts >= MOST_STARTS or time.monotonic() - self._progress >= 60):
                    await asyncio.to_thread(door().check, self._core, 30)
                    self._progress = time.monotonic()
                if {i for _, _, r in new.rows if r.get("type") == "obs-turn" for i in r["ids"]} - {
                        e["id"] for e in now.ended}:
                    # It ended after we asked. The database knew it before the file.
                    now = await asyncio.to_thread(door().standing, self._agent)
            except DoorClosed as exc:
                # Nothing is shown or started until somebody has mended it.
                if waits != str(exc):
                    waits = str(exc)
                    logger.warning("[core] waiting agent=%s: %s", self._agent, exc)
                    await self._warn('core reader waiting; check door and file')
                    yield StatusEvent("status", f"waiting: {exc}")
                await asyncio.sleep(2)
                continue
            if watch:
                if new.rows or now.ended:
                    await asyncio.to_thread(watch.rows, door().home, self._agent, now, new.rows)
                if watch.stalled(now, self._starts >= MOST_STARTS):
                    await asyncio.to_thread(core_rollout.alarm, watch.path, 'no progress or repeated failed starts', self._agent,
                                            stop=not watch.waiting or self._starts >= MOST_STARTS)
                    watch.reported = True
            # Report the last disposition only at completion. Setting OBS's
            # interrupt hook mid-run would also stop the next input's tools.
            for e in now.ended:
                if e['goes'] != 'work':
                    interrupted = e['how'] == 'stopped'
            ended = {e["id"]: e for e in now.ended}
            over: list[str] = []
            for file, start, row in new.rows:
                if Path(file).stem != self._sessions.session_id:
                    self._moves(Path(file).stem)
                kind = row.get("type")
                if kind == "obs-turn":
                    held = None
                    ids = [i for i in row["ids"] if i in ended]
                    over += ids
                    async for event in self._ends([ended.pop(i) for i in ids]):
                        yield event
                    continue
                if kind == "assistant" and held is None:
                    # Telegram may still be grouping tools, even without text.
                    # Only ResponseEnd flushes everything; outbox receipts deduplicate replays.
                    held = (file, start)
                async for event in self._shows(kind, row):
                    yield event
            at, to = new.at, new.to
            for id, one in ended.items():
                # Over, and the file doesn't say so: it was stopped before anybody read it, or the
                # process died just then.
                late[id] = late.get(id, 0) + 1
                if one["goes"] == "work" or not one["read"]:
                    over.append(id)
                elif late[id] > 5 and not now.runs:
                    held = None
                    over.append(id)
                    async for event in self._ends([one]):
                        yield event
            done = not now.open and not new.rows and len(over) == len(ended)
            if done and held:
                held = None
                yield ResponseEndEvent()
            if over or (held or (at, to)) != noted:
                # Whoever got the events has put them into the outbox by now.
                noted = held or (at, to)
                await asyncio.to_thread(door().shown, self._agent, *noted, over)
            while not self._said.empty():
                detail = self._said.get_nowait()
                if detail != waits:
                    waits = detail
                    await self._warn('core reports a wait; check storage, guards and provider')
                    yield StatusEvent("status", detail)
            if done:
                if watch:
                    await asyncio.to_thread(watch.finish, door(), self._agent, now.path, self._accepted)
                break
            if not new.rows:
                if now.open:
                    async for event in self._runs(now):
                        yield event
                await self._pause(LOOK_SECONDS)
        self._sessions.touch()
        if interrupted:
            self._hooks.interrupt_requested = True
        yield DoneEvent()

    def _begins(self, path: str) -> str:
        return f"{Path(path).parent}/{self._agent}.jsonl"

    async def _last_answer(self, path: str) -> AsyncIterator[Any]:
        """It was over before OBS died, and whoever waits for this run hasn't heard. What's in the
        outbox already isn't sent again."""
        answer = await asyncio.to_thread(door().last_answer, self._agent)
        rows = await asyncio.to_thread(core_door.read_rows, door().home, path, 0) if answer else None
        for _, _, row in rows.rows if rows else []:
            if row.get("uuid") == answer:
                async for event in self._shows(row.get("type"), row):
                    yield event
                yield ResponseEndEvent()

    async def _leave(self, text: str | None = None) -> None:
        """Puts what OBS has for this agent into the database."""
        # Saved work predates the trigger. Anything queued while the route
        # was starting comes after it, including on a failed put and retry.
        if text and not any(m is self._trigger for m in self._pending):
            self._trigger = self._trigger or QueuedMessage(text=text)
            self._pending.append(self._trigger)
        self._pending.extend(_drain_queue(self._hooks.message_queue))
        # A stopped prefix cannot start a turn of its own. Carry it into
        # the very same branch as the message that revives this topic.
        prefix = 0
        while prefix < len(self._pending) and self._pending[prefix].stopped:
            prefix += 1
        group, rest = first_routing_group(self._pending[prefix:])
        switch = bool(group and group[0].reply_to_message_id is not None)
        if text is None and switch:
            return  # the next run chooses that branch
        group = self._pending[:prefix] + group
        if not group:
            return
        messages, sources = [], {}
        for item in group:
            own = text and item is self._trigger
            spare = self._spare.setdefault(id(item), os.urandom(16).hex())
            message = as_message(item, self._chat, timer=self._timer if own else None, spare=spare)
            if own:
                message.id = self._source_id or message.id
                self._own, message.text = message.id, text
            if own and self._source_id:
                message.sender = {'timer': self._timer} if self._timer else {'obs': 'task launch'}
                if self._launcher and not self._timer:
                    message.sender['launcher'] = dict(zip(('team', 'agent'), self._launcher))
            elif self._chat is not None and (item.telegram_message_id or 0) > 0:
                sources[message.id] = (_bot_id(self._sessions), self._chat, item.telegram_message_id)
            self._items[message.id] = item
            messages.append(message)
        if self.note and not text:
            messages[0].text = f"{self.note}\n\n{messages[0].text}"
        messages[0].first = self._first
        try:
            accepted = await asyncio.to_thread(door().put, self._agent, messages, path=self._new_path,
                                               turn=self._caller, telegram=sources, route=self._route, owner=self._owner,
                                               switch=switch)
        except core_door.Superseded as exc:
            self._pending = [item for m, item in zip(messages, group) if m.id not in exc.args[1]] + rest
            raise
        except core_door.Refused:
            self._sessions.launched_by = None
            raise
        self._accepted.update(accepted)
        for item in group:
            self._spare.pop(id(item), None)
        if accepted:
            self._caller = self._new_path = self._sessions.launched_by = None
        self._pending, self._first, self.note = rest, None, ""
        if accepted and getattr(self, 'on_accepted', None):
            self.on_accepted(group)

    async def _pause(self, seconds: float) -> None:
        """Or until OBS gets another message for this agent."""
        if self._hooks.message_queue.empty():
            self._hooks.inbound_queued.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._hooks.inbound_queued.wait(), seconds)

    # --- its process

    async def _runs(self, now: core_door.Standing) -> AsyncIterator[Any]:
        if alive(self._sessions):
            return
        if now.runs:
            # Left over from an OBS that died. It ends after its running call, and the next one goes on.
            if self._starts == 0:
                self._starts = 1
                yield StatusEvent("status", "waiting: an earlier process is finishing")
            return
        if self._starts:
            await asyncio.sleep(min(2 ** (self._starts - 1), 8))
        if self._starts >= MOST_STARTS:
            raise RuntimeError(f"the core ended {self._starts} times without doing anything; its log is in OBS's")
        self._starts += 1
        await start(self._sessions, self._said)

    def _moves(self, session: str) -> None:
        """The agent goes on in a new session."""
        from obs_agent.cli_runtime import inherit_continuation

        old = self._sessions.session_id
        inherit_continuation(self._agent, session, self._sessions.config.telegram_state_db_path)
        self._sessions.set_session_id(session)
        logger.info("[core] agent=%s goes on in a new session %s after %s", self._agent, session, old)

    # --- rows as events

    @staticmethod
    def _blocks(row: dict) -> list[dict]:
        content = (row.get("message") or {}).get("content")
        return content if isinstance(content, list) else [{"type": "text", "text": content}] if content else []

    async def _shows(self, kind: str | None, row: dict) -> AsyncIterator[Any]:
        if kind == "obs-input":
            mid = row.get('id') or ''
            item = self._items.pop(mid, None)
            origin = row.get('from')
            number = origin.get('message') if isinstance(origin, dict) else None
            if isinstance(number, str) and number.isdecimal() and mid == message_id('telegram', self._chat, number):
                self.telegram_ids[mid] = int(number)
            if mid == self._own:
                return
            items = [item] if item else []
            yield StatusEvent(
                "queue_delivered", "queued message delivered", count=1, messages=queued_texts(items),
                direct_human="person" in (row.get("from") or {}) if isinstance(row.get("from"), dict) else False,
                teammates=tuple(i.teammate for i in items if i.teammate is not None),
                callback_ids=tuple(i.callback_id for i in items if i.callback_id),
            )
        elif kind == "assistant":
            message = row["message"]
            usage = message.get("usage")
            if isinstance(usage, dict):
                self._hooks.last_result_data = {
                    "session_id": self._sessions.session_id, "num_turns": None, "total_cost_usd": None,
                    "duration_ms": None,
                    "usage": {k: usage.get(k) for k in ("input_tokens", "output_tokens",
                                                        "cache_creation_input_tokens", "cache_read_input_tokens")},
                }
            self._seq += 1
            said = False
            for block in self._blocks(row):
                if block.get("type") == "tool_use":
                    yield StatusEvent("tool_use", summarize_tool_use(block.get("name", ""), block.get("input") or {}))
                elif block.get("type") == "thinking":
                    yield StatusEvent("thinking", (block.get("thinking") or "").strip() or "thinking...")
                elif block.get("type") == "text":
                    said = True
                    yield TextEvent(text=block["text"], role="assistant", msg_seq=self._seq)
            yield TurnEndEvent(jsonl_uuid=row.get("uuid"), message_role="assistant", has_text=said)
        elif kind == "user":
            yield TurnEndEvent(jsonl_uuid=row.get("uuid"), message_role="user", has_text=False)
        elif kind == 'obs-state' and row.get('state') == 'continued' and row.get('notice'):
            senders = await asyncio.to_thread(door().senders, self._agent, row.get('affected', []))
            yield StatusEvent('core_notice', row['notice'], notice_key=f"notice:{self._agent}:{row['in']}",
                              notice_senders=senders)
        elif kind == "obs-state" and row.get("state") == "waiting":
            yield StatusEvent("status", f"waiting: {row.get('why') or 'no reason given'}")
        elif kind == "obs-alert":
            logger.warning("[core] agent=%s says: %s", self._agent, row.get("what"))
            senders = await asyncio.to_thread(door().senders, self._agent, row.get('affected', []))
            if senders:
                yield StatusEvent('core_waiting', row['what'], notice_key=f"waiting:{self._agent}:{row['affected'][0]}",
                                  notice_senders=senders)

    async def _ends(self, ended: list[dict]) -> AsyncIterator[Any]:
        hows = {e["how"] for e in ended if e["goes"] != "work"}
        why = next((e["why"] for e in ended if e["why"]), None)
        if "failed" in hows:
            failed_id = next(e['id'] for e in ended if e['goes'] != 'work' and e['how'] == 'failed')
            senders = await asyncio.to_thread(door().senders, self._agent, [e['id'] for e in ended if e['how'] == 'failed'])
            if senders:
                yield StatusEvent('core_return', why or 'the turn failed', notice_key=f'failed:{self._agent}:{failed_id}',
                                  notice_senders=senders)
            yield TurnEndEvent(is_error=True, error_key=f'error:{self._agent}:{failed_id}',
                               error_text=f"error: {why or 'the turn failed'}")
        stopped = next((e for e in ended if e['goes'] != 'work' and e['how'] == 'stopped' and e['why']), None)
        if stopped:
            yield StatusEvent('core_notice', f"Stopped: {stopped['why']}",
                              notice_key=f"stop:{self._agent}:{stopped['id']}")
        if "nothing" in hows:
            yield StatusEvent("status", "it ended without a text")
        if "dropped" in hows:
            yield StatusEvent("status", f"a message was held back: {why or 'by a hook'}")
        if hows - {"dropped"}:
            yield ResponseEndEvent()


def alive(sessions: SessionManager) -> bool:
    process = getattr(getattr(sessions._client, "_transport", None), "_process", None)
    return process is not None and process.returncode is None


async def start(sessions: SessionManager, said: asyncio.Queue[str] | None = None) -> None:
    """Starts the process of an agent of the core. It ends by itself when nothing is left to do."""
    if alive(sessions):
        return
    # A detached wake has no foreground run to refresh the guard checks.
    if (said is None or not sessions.core) and await asyncio.to_thread(core_of, sessions) is None:
        raise RuntimeError(f"the core's binary for session={sessions.session_id} is gone")
    await _gives_back(sessions, sessions._client)
    client = await sessions.get_client()
    sessions._entry_file_context_pending = False  # it's in the first message
    # Already written down, because the session was known. Later it would undo ``back_to_today``.
    sessions._pending_cli_runtime = None

    async def listens() -> None:
        # Only its tools and hooks go over this line, and the client answers those. Read it, so that it
        # never fills up, and give back the client's place when the process has ended.
        try:
            async for message in client.receive_messages():
                data = getattr(message, "data", None) or {}
                if said is not None and data.get("status") == "waiting":
                    said.put_nowait(f"waiting: {data.get('summary')}")
        except Exception as exc:
            logger.warning("[core] process of session=%s ended: %s", sessions.session_id, exc)
        await _gives_back(sessions, client)

    task = asyncio.create_task(listens())
    _listening.add(task)
    task.add_done_callback(_listening.discard)


async def _gives_back(sessions: SessionManager, client: Any) -> None:
    """Closes our side of a process that has ended, unless there's a new one already."""
    async with sessions._lock:
        if client is not None and sessions._client is client:
            await sessions._disconnect_unlocked()


_listening: set[asyncio.Task] = set()


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 3 or sys.argv[1] != "back":
        sys.exit("python -m obs_agent.core_runner back SESSION: the conversation goes back to today's binary")
    for text in back_to_today(sys.argv[2]):
        print("never read:", text)
    print("It's on today's binary from its next turn on.")
