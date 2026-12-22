"""Readable Telegram topic titles for children of a recording-marked agent.

obs-76.3 names every such child ``R38 worker <hex>``, because a name its launcher chose could carry recording
detail to hosted agents. Daniel then saw hundreds of identical topics (2026-12-22). The child keeps that neutral
name as its identity; only its topic title says what it does.

Nothing the launcher wrote is copied. Its name selects one role from ``_ROLES`` and at most one past calendar
date, which is parsed and printed again; without a date, the day in the launcher's own title is used. A title is therefore safe wherever it is shown.
"""

from __future__ import annotations

import re
from datetime import date

FALLBACK_ROLE = "helper"
FALLBACK_TREE = "Local"
_EARLIEST = date(2024, 1, 1)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# The day in a title this module wrote, so a helper shows the day its launcher works on.
_TITLE_DAY = re.compile(rf", (\d{{1,2}} (?:{'|'.join(_MONTHS)})(?: 20\d\d)?) \([0-9a-f]{{6}}\)", re.ASCII)
_DATE = re.compile(r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)", re.ASCII)

# First match wins: what an agent does to a thing (review, fix) comes before the thing (note, question).
_ROLES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (role, re.compile(rf"(?<![a-z])(?:{words})(?![a-z])"))
    for role, words in (
        ("audit", r"audit(?:or|s)?"),
        ("reviewer", r"review(?:er|s)?|verif(?:y|ier|ies|ication)|check(?:er|s)?|gate|judge"),
        ("probe", r"probes?"),
        ("fixer", r"fix(?:er|es)?|repairs?|correct(?:ion|ions)?"),
        ("day note holder", r"holder"),
        ("morning questions", r"morning[\s_-]+questions?"),
        ("questions", r"questions?"),
        ("note writer", r"notes?|writer|write"),
        # PI names a day's readers "day <date> <word>".
        ("day reader", r"(?:day|late|recording|transcript)[\s_-]*(?:re)?read(?:er|ers|ing)?|addendum|day[\s_-]+20\d\d-\d\d-\d\d"),
        ("morning update", r"morning"),
        ("timeline", r"timeline"),
        ("calendar and tasks", r"calendar|tasks?|tasknotes?"),
        ("messages reader", r"messag(?:es|ing)|chats?|mail"),
        ("search", r"search|find|lookup|query"),
        ("commands", r"run(?:ner)?|commands?|commit|script"),
        ("reader", r"read(?:er|ers|ing)?"),
        ("links", r"links?|adjudicat(?:e|ion)"),
        ("hypotheses", r"hypothes[ie]s"),
        ("context", r"context|background"),
        ("day work", r"days?"),
    )
)
ROLES = tuple(role for role, _ in _ROLES) + (FALLBACK_ROLE,)


def tree_label(team_name: str | None) -> str:
    from obs_agent.spark_night import PI_TEAM

    if team_name == PI_TEAM:
        return "PI"
    if re.fullmatch(r"\d{4}(?:-\d\d){4}-checkins", team_name or ""):
        return "Check-ins"
    return FALLBACK_TREE


def role_for(launcher_name: str | None) -> str:
    text = (launcher_name or "").lower()
    return next((role for role, pattern in _ROLES if pattern.search(text)), FALLBACK_ROLE)


def past_date(launcher_name: str | None, *, today: date) -> str | None:
    """The first real calendar date in the name that is not in the future, printed as ``21 Dec``."""
    for year, month, day in _DATE.findall(launcher_name or ""):
        try:
            found = date(int(year), int(month), int(day))
        except ValueError:
            continue
        if _EARLIEST <= found <= today:
            suffix = "" if found.year == today.year else f" {found.year}"
            return f"{found.day} {_MONTHS[found.month - 1]}{suffix}"
    return None


def readable_title(
    *, launcher_name: str | None, team_name: str | None, worker_id: str, today: date, parent_title: str | None = None
) -> str:
    """``PI day reader, 21 Dec (d692f2)``; ``worker_id`` is the hex in the child's neutral name."""
    title = f"{tree_label(team_name)} {role_for(launcher_name)}"
    when = past_date(launcher_name, today=today)
    if when is None and (inherited := _TITLE_DAY.search(parent_title or "")):
        when = inherited[1]
    return f"{title}, {when} ({worker_id})" if when else f"{title} ({worker_id})"
