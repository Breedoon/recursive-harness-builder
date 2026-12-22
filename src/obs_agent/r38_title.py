"""Readable Telegram topic titles for children of a recording-marked agent.

obs-76.3 names every such child ``R38 worker <hex>``, because a name its launcher chose could carry recording
detail to hosted agents. Daniel then saw hundreds of identical topics (2026-12-22). The child keeps that neutral
name as its identity; only its topic title says what it does.

Nothing the launcher wrote is copied. Its name selects one role from ``_ROLES``. A role that works on a day also
shows the date in that name, parsed and printed again; any other role shows only the day in its launcher's title,
because a date in a search or probe name may be a fact from a recording. A title is therefore safe wherever it
is shown.
"""

from __future__ import annotations

import re
from datetime import date

FALLBACK_ROLE = "helper"
FALLBACK_TREE = "Local"
_EARLIEST = date(2024, 1, 1)
_DATE = re.compile(r"(?<!\d)(20\d\d-\d\d-\d\d)(?!\d)", re.ASCII)

# (role, works on a day, words). First match wins: what an agent does (review, probe) comes before what it
# does it to (note, question).
_ROLES: tuple[tuple[str, bool, re.Pattern[str]], ...] = tuple(
    (role, by_day, re.compile(rf"(?<![a-z])(?:{words})(?![a-z])"))
    for role, by_day, words in (
        ("audit", True, r"audit(?:or|s)?"),
        ("reviewer", True, r"review(?:er|s)?|verif(?:y|ier|ies|ication)|(?:re)?check(?:er|s)?(?![\s_-]*ins?\b)|gate|judge"),
        ("probe", False, r"probes?"),
        ("fixer", False, r"fix(?:er|es)?|repairs?|correct(?:ion|ions)?"),
        ("day note holder", True, r"holder"),
        ("morning questions", True, r"morning[\s_-]+questions?"),
        ("questions", True, r"questions?"),
        ("note writer", True, r"notes?|writer|write"),
        # PI names a day's readers "day <date> <word>", whatever the word.
        ("day reader", True,
         r"(?:day|late|recording|transcript)[\s_-]*(?:re)?read(?:er|ers|ing)?|addendum|day[\s_-]+20\d\d-\d\d-\d\d"),
        ("morning update", True, r"morning"),
        ("timeline", True, r"timeline"),
        ("calendar and tasks", False, r"calendar|tasks?|tasknotes?"),
        ("messages reader", False, r"messag(?:es?|ing)|chats?|mail"),
        ("search", False, r"search|find|lookup|query"),
        ("commands", False, r"run(?:ner)?|commands?|commit|script"),
        ("reader", False, r"read(?:er|ers|ing)?"),
        ("links", False, r"links?|adjudicat(?:e|ion)"),
        ("hypotheses", False, r"hypothes[ie]s"),
        ("context", False, r"context|background"),
        ("day work", True, r"days?"),
    )
)


def tree_label(team_name: str | None) -> str:
    from obs_agent.spark_night import PI_TEAM

    if team_name == PI_TEAM:
        return "PI"
    if re.fullmatch(r"\d{4}(?:-\d\d){4}-checkins", team_name or ""):
        return "Check-ins"
    return FALLBACK_TREE


def role_for(launcher_name: str | None) -> tuple[str, bool]:
    text = (launcher_name or "").lower()
    return next(((role, by_day) for role, by_day, words in _ROLES if words.search(text)), (FALLBACK_ROLE, False))


def past_date(text: str | None, *, today: date) -> str | None:
    """The first real calendar date in ``text`` that is not in the future, as ``2026-12-21``."""
    for value in _DATE.findall(text or ""):
        try:
            found = date.fromisoformat(value)
        except ValueError:
            continue
        if _EARLIEST <= found <= today:
            return found.isoformat()
    return None


def readable_title(
    *, launcher_name: str | None, team_name: str | None, worker_id: str, today: date, parent_title: str | None = None
) -> str:
    """``PI day reader, 2026-12-21 (d692f2)``; ``worker_id`` is the hex in the child's neutral name."""
    role, by_day = role_for(launcher_name)
    when = (past_date(launcher_name, today=today) if by_day else None) or past_date(parent_title, today=today)
    title = f"{tree_label(team_name)} {role}"
    return f"{title}, {when} ({worker_id})" if when else f"{title} ({worker_id})"
