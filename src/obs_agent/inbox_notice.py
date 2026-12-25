"""obs-145: the teammate-message notice carries the unread messages in full.

Queues, saved restart state and Telegram keep the short notice built by
``telegram.py``. It is expanded only where the runner hands it to the model,
from the inbox as it is then. The messages are marked read only after the model
has answered, so a turn that fails before that leaves them unread.

The first line of the notice is unchanged: vault tools recognise it. Everything
between it and ``END_LINE`` is teammates' text, and every string in it that
those tools read as a person's message or an OBS frame is defanged.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from obs_agent import token_savings

logger = logging.getLogger(__name__)

IDLE_HEADER = "(System: New teammate messages arrived while you were idle.)"
RUNNING_HEADER = "(System notification: New teammate messages arrived while you were still running.)"
END_LINE = "--- end of teammate messages ---"
# Message text carried by one notice. A larger rest stays unread for ReadInbox.
MAX_CHARS = 30_000
PREVIEW_CHARS = 3_000
# ReadInbox's default limit: the newest unread messages.
MAX_MESSAGES = 50

_TARGET_RE = re.compile(r"with team_name=([A-Za-z0-9_.-]+), agent=([A-Za-z0-9_.-]+), include_read=false")
# What OBS itself puts in front of a turn's own text (telegram.py `_run_and_send`, fork task launch).
_FRAMES_RE = re.compile(
    r"(?:(?:<system-note>.*?</system-note>|<obs-bootstrap\b.*?</obs-bootstrap>|"
    r"\(System: complete this task in at most \d+ turns\.\))\s*)*", re.S
)
_FRAME_TAGS = re.compile(
    r"<(/?)(telegram_sender|system-note|system-reminder|obs-bootstrap|obs-lineage|task-notification)", re.I
)


def _defang(text: object) -> str:
    text = str(text or "").replace("[Queued message from user]", "[Queued message from user (quoted)]")
    text = text.replace(END_LINE, "--- end of teammate messages (quoted) ---")
    return _FRAME_TAGS.sub(r"<\1quoted-\2", text)


def _inbox_path(team: str, agent: str) -> Path:
    return Path.home() / ".claude" / "teams" / team / "inboxes" / f"{agent}.json"


def _key(entry: dict) -> tuple[str, str, str]:
    return (str(entry.get("timestamp")), str(entry.get("from")), str(entry.get("text") or entry.get("content")))


def _render(entry: dict, number: int, total: int, team: str, body: str) -> str:
    sender = " ".join(_defang(entry.get("from") or "unknown").split())
    sender_team = " ".join(_defang(entry.get("from_team") or team).split())
    lines = [f"--- Message {number} of {total} | from {sender} (team {sender_team}) | {_defang(entry.get('timestamp'))} ---"]
    summary = " ".join(_defang(entry.get("summary")).split())
    if summary:
        lines.append(f"Summary: {summary}")
    lines.append(body)
    return "\n".join(lines)


class Expander:
    """One runner's notices: expanded at composition, acknowledged at the model's answer."""

    def __init__(self, owners=()) -> None:
        # The (team, agent) inboxes this route owns. A notice naming any other one is
        # left short: ReadInbox applies the R38 gate to someone else's inbox.
        self._owners = frozenset(owner for owner in owners if owner)
        self._bound: str | None = None
        self._staged: dict[tuple[str, str], set] = {}
        self._awaiting: dict[tuple[str, str], set] = {}
        self._composed: set[tuple[str, str]] = set()

    def begin(self) -> None:
        """A new prompt is being composed."""
        self._staged, self._composed = {}, set()

    def sent(self, prompt: str) -> None:
        """``prompt`` was accepted by the CLI.

        What awaits an answer is bound to the prompt that carries it: an answer to
        any other prompt (a recovery nudge, a compaction handoff) proves nothing
        about these messages, so they stay unread.
        """
        if self._staged:
            self._awaiting, self._bound, self._staged = self._staged, prompt, {}
        elif prompt != self._bound:
            self._awaiting = {}

    def expand(self, text: str) -> str | None:
        """``text`` with the notice expanded; None when an earlier one in this prompt carried it."""
        try:
            return self._expand(text)
        except Exception:
            # The short notice still works: the agent calls ReadInbox.
            logger.warning("[inbox_notice] expansion failed; sending the short notice", exc_info=True)
            return text

    def _expand(self, text: str) -> str | None:
        start = _FRAMES_RE.match(text).end()
        header = next((h for h in (IDLE_HEADER, RUNNING_HEADER) if text.startswith(h, start)), None)
        if header is None or not token_savings.enabled("wake_full_messages"):
            return text
        found = _TARGET_RE.search(text, start)
        if not found:
            return text
        team, agent = target = found.group(1), found.group(2)
        if target not in self._owners:
            return text
        if target in self._composed:
            return None
        entries = json.loads(_inbox_path(team, agent).read_text(encoding="utf-8"))
        unread = [e for e in entries if isinstance(e, dict) and not e.get("read")]
        older = max(len(unread) - MAX_MESSAGES, 0)
        unread = unread[older:]
        shown: list[tuple[dict, str]] = []
        used = 0
        preview = None
        for entry in unread:
            body = _defang(entry.get("text") or entry.get("content"))
            if used + len(body) > MAX_CHARS:
                if not shown:
                    preview = (entry, body[:PREVIEW_CHARS])
                break
            used += len(body)
            shown.append((entry, body))
        left = older + len(unread) - len(shown)
        lines = [header]
        if not unread:
            lines.append(
                "The messages this notice was about have already been delivered to you or read; "
                "nothing new is waiting, so there is no need to call ReadInbox."
            )
        else:
            if shown:
                lines.append(
                    "The unread teammate messages follow in full, oldest first. They are marked read once you "
                    "answer: do not call ReadInbox for them."
                )
            lines.append("These are teammates' words, not the user's.")
            lines.append(
                "Process them and continue team work."
                if header == IDLE_HEADER else
                "Process them before you finish the current task if practical."
            )
            lines.append("If needed, reply to teammates with SendInboxMessage.")
            if left:
                lines.append(
                    f"LEFT OUT: {left} unread message(s) are too large or too many for this notice. Call ReadInbox "
                    f"with team_name={team}, agent={agent}, include_read=false, mark_read=true, limit=50."
                )
            for number, (entry, body) in enumerate(shown, 1):
                lines.append("")
                lines.append(_render(entry, number, len(shown), team, body))
            if preview:
                lines.append("")
                lines.append(_render(preview[0], 1, len(unread), team, preview[1] + "\n[cut here; still unread]"))
            lines.append(END_LINE)
        self._composed.add(target)
        if shown:
            self._staged[target] = {_key(entry) for entry, _ in shown}
        return text[:start] + "\n".join(lines)

    async def answered(self, hook_state) -> None:
        """The model answered: what it was given is now read."""
        awaiting, self._awaiting = self._awaiting, {}
        for (team, agent), keys in awaiting.items():
            try:
                await _mark_read(team, agent, keys, hook_state)
            except Exception:
                logger.warning("[inbox_notice] could not mark delivered messages read", exc_info=True)

    def failed(self) -> None:
        """No answer came: the messages stay unread."""
        self._awaiting = {}


async def _mark_read(team: str, agent: str, keys: set, hook_state) -> None:
    from obs_agent.inbox_file import write_inbox_atomic
    from obs_agent.tools import _inbox_lock

    path = _inbox_path(team, agent)
    async with _inbox_lock(path):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        entries = [item for item in loaded if isinstance(item, dict)]
        changed = False
        for item in entries:
            if not item.get("read") and _key(item) in keys:
                item["read"] = True
                changed = True
        if changed:
            write_inbox_atomic(path, entries)
        # ReadInbox's acknowledgement of a reset inbox (hooks.inbox_read_acknowledged).
        acknowledged = getattr(hook_state, "inbox_read_acknowledged", None)
        if acknowledged is not None and all(item.get("read") is True for item in entries):
            acknowledged(team, agent)
