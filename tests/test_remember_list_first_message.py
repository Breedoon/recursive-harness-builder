"""vault-6l11l.3: Daniel's remember list rides in a new chat's first message from him."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from obs_agent import telegram as tg
from obs_agent.queueing import QueuedMessage
from obs_agent.telegram import TelegramBot, TelegramRoute

DANIEL, PATI = 227177188, 1350518665
NOTE = """---
created: 2026-12-23
---

# Remember for next time

Intro text, not a line.

%% example, not a line: - Something. %%src: aaaaaaaa:bbbbbbbb%% %%

## Accounts

- Use Witosa as the mailing address. [[x|y]] %%src: eb000000:11111111%%
- A line without a source is skipped.
- Old mail.com addresses exist. %%src: cf7b4545:cb882c8a%%
"""


def _vault(config) -> Path:
    path = Path(config.vault_path) / tg._REMEMBER_LIST_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(NOTE, encoding="utf-8")
    return path


def test_block_lists_sourced_lines_inside_a_system_note(config):
    _vault(config)
    block = tg._remember_list_block(config.vault_path)
    assert block.startswith("<system-note>\n<remember-list") and block.endswith("</remember-list>\n</system-note>")
    assert "- Use Witosa as the mailing address. [[x|y]] (his words: eb000000:11111111)" in block
    assert "- Old mail.com addresses exist. (his words: cf7b4545:cb882c8a)" in block
    assert "without a source" not in block and "%%" not in block and "Intro text" not in block


def test_block_is_capped_and_missing_note_gives_nothing(config, monkeypatch):
    path = _vault(config)
    path.write_text("\n".join(f"- line {i} {'x' * 90} %%src: aaaaaaaa:{i:08d}%%" for i in range(400)), encoding="utf-8")
    block = tg._remember_list_block(config.vault_path)
    assert len(block) <= tg._REMEMBER_LIST_MAX_CHARS + 200
    assert "(list cut here; the rest is in the note)" in block
    path.unlink()
    assert tg._remember_list_block(config.vault_path) == ""


class _Stop(Exception):
    pass


async def _first_message_text(config, monkeypatch, *, sender, session_id=None):
    _vault(config)
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    state = bot._get_state(TelegramRoute(chat_id=67890, thread_id=None))
    if session_id:
        state.session_manager.set_session_id(session_id)
    seen: list[str] = []

    class FakeRunner:
        remaining_pending: list = []

        def __init__(self, *args, **kwargs):
            pass

        def __getattr__(self, name):
            return MagicMock()

        def run(self, text):
            seen.append(text)
            raise _Stop

    monkeypatch.setattr(tg, "ConversationRunner", FakeRunner)
    bot._resolve_session_for_trigger = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(state.session_manager, "get_client", AsyncMock())
    trigger = QueuedMessage(text="hello", telegram_message_id=7, direct_human=sender in (DANIEL, PATI),
                            sender_user_id=sender)
    bot._send_system_message = AsyncMock()
    try:  # the fake runner stops the turn right after the message is built
        await bot._run_and_send(state=state, user_text="hello", bot=MagicMock(), trigger_message=trigger,
                                direct_human=trigger.direct_human)
    except Exception:
        pass
    assert len(seen) == 1
    return seen[0]


@pytest.mark.asyncio
async def test_new_chat_first_message_from_daniel_carries_the_list(config, monkeypatch):
    text = await _first_message_text(config, monkeypatch, sender=DANIEL)
    assert text.startswith("<system-note>\nTime: ")
    assert "<remember-list" in text and "Use Witosa" in text
    assert text.rstrip().endswith("hello")  # his words stay last
    assert text.index("</remember-list>") < text.rindex("hello")


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", [PATI, None])
async def test_others_and_agents_do_not_get_it(config, monkeypatch, sender):
    text = await _first_message_text(config, monkeypatch, sender=sender)
    assert "<remember-list" not in text


@pytest.mark.asyncio
async def test_an_existing_session_does_not_get_it_again(config, monkeypatch):
    text = await _first_message_text(config, monkeypatch, sender=DANIEL, session_id="sid-existing")
    assert "<remember-list" not in text
