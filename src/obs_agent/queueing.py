"""Shared queue payload helpers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class QueuedMessage:
    """A user message waiting to be injected into a later turn."""

    text: str
    telegram_message_id: int | None = None
    reply_to_message_id: int | None = None
    direct_human: bool = False
    callback_id: str | None = None
    # vault-b22t.5: (team, agent, fingerprint) of the teammate message a notice
    # announces; carried across restarts so it is not announced twice.
    inbox_key: tuple[str, str, str] | None = None
    # Display metadata only. Never concatenate this into the model prompt.
    teammate: tuple[str, str, str] | None = None
    # Telegram user id of a person's message (vault-6l11l.3: his remember list).
    sender_user_id: int | None = None
    # obs-145: came before a /stop; waits for the next message, never starts a turn.
    stopped: bool = False

    @property
    def is_human(self) -> bool:
        """A Telegram message from a person, as opposed to a teammate or system notice."""
        return self.telegram_message_id is not None


def coerce_queued_message(item: QueuedMessage | str) -> QueuedMessage:
    """Normalize legacy string queue items into ``QueuedMessage`` objects."""

    if isinstance(item, QueuedMessage):
        return item
    return QueuedMessage(text=str(item))


def first_routing_group(items: list[QueuedMessage]) -> tuple[list[QueuedMessage], list[QueuedMessage]]:
    """Take one contiguous batch without coalescing different reply targets."""
    if not items:
        return [], []
    target = items[0].reply_to_message_id
    for index, item in enumerate(items[1:], 1):
        if item.reply_to_message_id != target:
            return items[:index], items[index:]
    # Callers release ownership by deleting this prefix in place. Keep
    # the submitted items alive for the delivery receipt and callbacks.
    return list(items), []


def queued_texts(items: list[QueuedMessage | str]) -> list[str]:
    """Extract plain message text for prompts and status payloads."""

    return [coerce_queued_message(item).text for item in items]
