"""Daniel 2026-12-24 (dffa1f25:bd79a65c): t.me inside Telegram, where tg:// asks him to confirm; tg:// outside it."""
from types import SimpleNamespace

from obs_agent.telegram import TelegramBot, TelegramRoute

ROUTE = TelegramRoute(chat_id=-10067890, thread_id=321)
TOPIC, MESSAGE = "https://t.me/c/67890/321", "https://t.me/c/67890/321/900"


def bare_bot():
    return TelegramBot.__new__(TelegramBot)


def test_links_obs_puts_into_telegram():
    bot = bare_bot()
    assert bot._build_topic_link(ROUTE) == TOPIC
    assert bot._build_message_link(ROUTE, 900) == MESSAGE
    assert bot._build_message_link(TelegramRoute(chat_id=-10067890, thread_id=None), 55) == "https://t.me/c/67890/55"


def test_notes_form():
    to_notes = TelegramBot._notes_link
    assert to_notes(TOPIC) == "tg://privatepost?channel=67890&post=321&thread=321"
    assert to_notes(MESSAGE) == "tg://privatepost?channel=67890&post=900&thread=321"
    assert to_notes("https://t.me/c/67890/42", in_topic=False) == "tg://privatepost?channel=67890&post=42"
    assert to_notes("https://example.org/x") == "https://example.org/x"


def test_launch_result_gives_agents_both_forms():
    lines = bare_bot()._build_fork_task_launch_text(task_id="t", output_file=None, topic_link=MESSAGE,
                                                    task_label="AgentTask").splitlines()
    assert f"telegram_topic: {MESSAGE} (use this in Telegram messages)" in lines
    assert ("telegram_topic_for_notes: tg://privatepost?channel=67890&post=900&thread=321 "
            "(use this in notes and files)") in lines


def test_completion_notice_gives_agents_both_forms():
    bot = bare_bot()
    bot._r38_outbound = lambda **k: ("done", False)
    bot._record_summary = lambda record: "summary"
    bot._record_status_for_notification = lambda record: "idle"
    bot._record_output_file = lambda record: None
    record = SimpleNamespace(child_route=ROUTE, parent_route=ROUTE, result_text="done", error=None, agent_name="a",
                             task_id="t", tool_use_id=None, usage_total_tokens=0, usage_tool_uses=0,
                             usage_duration_ms=0, child_completion_message_id=900)
    lines = bot._build_fork_task_notification_xml(record).splitlines()
    assert lines[-2:] == [
        f"Telegram topic: {MESSAGE} (use this in Telegram messages)",
        "Telegram topic outside Telegram: tg://privatepost?channel=67890&post=900&thread=321 (use this in notes and files)"]
