"""vault-efwln: a one-shot checkpoint reset is not starved by overdue one-shots.

2026-12-01 Check-ins: reset 8b0da50a (interval 5 s, max_runs 1, reset_session)
waited hours: re-anchored at every turn end, so older overdue one-shots sorted
ahead of it and kept running on the oversized context it was meant to drop.
"""
from unittest.mock import patch

from obs_agent.telegram import TelegramBot, TelegramRoute, _TopicScheduleRecord


def _rec(sid, route, *, next_run_at, reset=False, max_runs=None, kind="interval"):
    return _TopicScheduleRecord(
        schedule_id=sid, route=route, description=sid, schedule_mode=kind,
        cron_expr="0 7 * * *" if kind == "cron" else "", trigger_kind=kind,
        interval_seconds=5 if kind == "interval" else None, prompt="p",
        reset_session=reset, max_runs=max_runs, next_run_at=next_run_at,
    )


async def test_reset_one_shot_keeps_its_time_on_reanchor(config):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    route = TelegramRoute(chat_id=67890, thread_id=9101)
    bot._get_state(route)
    bot._register_topic_schedule(_rec("reset", route, next_run_at=900.0, reset=True, max_runs=1))
    bot._register_topic_schedule(_rec("keepwarm", route, next_run_at=900.0))
    with patch("obs_agent.telegram.time.time", return_value=1000.0):
        bot._reanchor_interval_schedules_for_route(route=route, base_ts=1000.0)
    assert bot._topic_schedules_by_id["reset"].next_run_at == 900.0
    assert bot._topic_schedules_by_id["keepwarm"].next_run_at == 1005.0  # ordinary intervals unchanged
    await bot.shutdown()


async def test_due_reset_starts_before_older_overdue_one_shots(config):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    route = TelegramRoute(chat_id=67890, thread_id=9102)
    bot._get_state(route)
    bot._register_topic_schedule(_rec("old-dayclose", route, next_run_at=100.0, kind="cron", max_runs=1))
    bot._register_topic_schedule(_rec("old-interval", route, next_run_at=200.0))
    bot._register_topic_schedule(_rec("reset", route, next_run_at=900.0, reset=True, max_runs=1))
    started = []
    with patch.object(bot, "_start_topic_schedule_task", side_effect=lambda r: started.append(r.schedule_id)), \
         patch("obs_agent.telegram.time.time", return_value=1000.0):
        await bot._run_due_interval_schedules()
    assert started[0] == "reset"
    assert started[1:] == ["old-dayclose", "old-interval"]
    await bot.shutdown()


async def test_not_yet_due_reset_stays_inactivity_based(config):
    bot = TelegramBot(config, fragment_gap=0.05, enable_background_poller=False)
    route = TelegramRoute(chat_id=67890, thread_id=9103)
    bot._get_state(route)
    rec = _rec("idle-reset", route, next_run_at=2000.0, reset=True, max_runs=1)
    rec.interval_seconds = 3600
    bot._register_topic_schedule(rec)
    with patch("obs_agent.telegram.time.time", return_value=1000.0):
        bot._reanchor_interval_schedules_for_route(route=route, base_ts=1000.0)
    assert bot._topic_schedules_by_id["idle-reset"].next_run_at == 4600.0
    await bot.shutdown()
