"""Health checks for Claude Code session JSONL files.

The runtime treats JSONL as append-only.  When Claude Code appends synthetic
API-error assistant rows, resuming the same session id replays those rows too.
This module identifies that poisoned tail and picks a safe, verbatim-copyable
UUID for recovery/forking without rewriting the original file.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import hashlib
import os
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from obs_agent.context_jsonl import find_session_jsonl
from obs_agent.core_door import is_core_file

LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


@dataclass(frozen=True)
class JsonlSessionHealth:
    """Summary of whether a session JSONL can be safely resumed as-is."""

    path: Path
    session_id: str
    total_entries: int
    last_uuid: str | None
    last_uuid_line: int | None
    last_real_assistant_uuid: str | None
    last_real_assistant_line: int | None
    first_poison_uuid: str | None
    first_poison_line: int | None
    last_poison_uuid: str | None
    last_poison_line: int | None
    safe_recovery_uuid: str | None
    safe_recovery_line: int | None
    uuid_line_numbers: Mapping[str, int]
    unsafe_uuids: frozenset[str]
    first_unsafe_tail_uuid: str | None = None
    first_unsafe_tail_line: int | None = None
    unsafe_tail_reason: str | None = None
    complete_message_targets: Mapping[str, str] = field(default_factory=dict)
    # UUIDs of the analyzed chain: the CLI's active chain, or the branch named
    # by ``branch_uuid``.
    chain_uuids: frozenset[str] = frozenset()
    # Poison rows on the chain that a later complete answer descends from
    # (vault-1bc2): API-accepted history, not unsafe for their descendants.
    recovered_poison_uuids: frozenset[str] = frozenset()

    @property
    def needs_recovery(self) -> bool:
        return self.first_unsafe_tail_uuid is not None and self.safe_recovery_uuid is not None

    def has_uuid(self, uuid: str | None) -> bool:
        return bool(uuid) and str(uuid) in self.uuid_line_numbers

    def is_uuid_safe(self, uuid: str | None) -> bool:
        if not uuid:
            return False
        value = str(uuid)
        return value in self.uuid_line_numbers and value not in self.unsafe_uuids


@dataclass(frozen=True)
class SafeJsonlTarget:
    """Resolved target UUID for a resume/fork operation."""

    health: JsonlSessionHealth
    target_uuid: str | None
    changed: bool
    reason: str | None = None
    # Set when the preferred UUID lies off the active chain: the analysis of
    # that UUID's own branch, on which the target was resolved (vault-w0eg).
    # ``health`` stays the active-chain analysis the CLI would resume.
    branch_health: JsonlSessionHealth | None = None


@dataclass(frozen=True)
class _ParsedEntry:
    line_no: int
    uuid: str | None
    parent_uuid: str | None
    type: str | None
    role: str | None
    model: str | None
    text: str
    is_error: bool
    is_synthetic: bool
    has_text: bool
    has_tool_use: bool
    obj: dict[str, Any]


def _entry_text(message: dict[str, Any]) -> tuple[str, bool, bool]:
    content = message.get("content")
    texts: list[str] = []
    has_text = False
    has_tool_use = False
    if isinstance(content, str):
        return content, bool(content), False
    if not isinstance(content, list):
        return "", False, False
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "tool_use":
            has_tool_use = True
        if item_type == "text" and isinstance(item.get("text"), str):
            has_text = True
            texts.append(item["text"])
    return "\n".join(texts), has_text, has_tool_use


def _parse_entry(line_no: int, raw: str) -> _ParsedEntry | None:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    message = obj.get("message")
    msg = message if isinstance(message, dict) else {}
    text, has_text, has_tool_use = _entry_text(msg)
    model = msg.get("model") if isinstance(msg.get("model"), str) else None
    error = msg.get("error")
    is_error = (
        bool(obj.get("isApiErrorMessage"))
        or (isinstance(error, str) and bool(error.strip()))
        or text.strip() == "Prompt is too long"
    )
    uuid = obj.get("uuid")
    parent_uuid = obj.get("parentUuid")
    entry_type = obj.get("type")
    role = msg.get("role")
    return _ParsedEntry(
        line_no=line_no,
        uuid=uuid if isinstance(uuid, str) and uuid else None,
        parent_uuid=parent_uuid if isinstance(parent_uuid, str) and parent_uuid else None,
        type=entry_type if isinstance(entry_type, str) else None,
        role=role if isinstance(role, str) else None,
        model=model,
        text=text,
        is_error=is_error,
        is_synthetic=model == "<synthetic>",
        has_text=has_text,
        has_tool_use=has_tool_use,
        obj=obj,
    )


def _is_real_assistant(entry: _ParsedEntry) -> bool:
    return (
        entry.type == "assistant"
        and entry.role == "assistant"
        and not entry.is_error
        and not entry.is_synthetic
        and bool(entry.uuid)
    )


def _completed_boundaries(
    entries: list[_ParsedEntry], targets: dict[str, str] | None = None,
) -> list[_ParsedEntry]:
    """Find complete API messages/tool rounds, not individual streamed rows."""
    groups: dict[str, list[_ParsedEntry]] = {}
    results: dict[str, _ParsedEntry] = {}
    for entry in entries:
        content = entry.obj.get("message", {}).get("content", [])
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tool_id = block.get("tool_use_id")
                    if isinstance(tool_id, str):
                        results[tool_id] = entry
        if _is_real_assistant(entry):
            message_id = entry.obj.get("message", {}).get("id") or entry.uuid
            groups.setdefault(message_id, []).append(entry)
    # An already persisted plain user message belongs to the prior API prefix
    # even if its answer was interrupted. Do not replace that request on recovery.
    boundaries = [entry for entry in entries if entry.type == "user" and entry.uuid
                  and not any(isinstance(block, dict) and block.get("type") == "tool_result"
                              for block in entry.obj.get("message", {}).get("content", []))]
    if targets is not None:
        for entry in boundaries:
            targets[entry.uuid] = entry.uuid
    from obs_agent.jsonl_replay import has_terminal_completion

    latest_group_start = max((group[0].line_no for group in groups.values()), default=0)
    for group in groups.values():
        tool_ids = {
            block["id"]
            for entry in group
            for block in entry.obj.get("message", {}).get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
            and isinstance(block.get("id"), str)
        }
        boundary = None
        members = list(group)
        if tool_ids and tool_ids <= results.keys():
            members += [results[t] for t in tool_ids]
            boundary = max(members, key=lambda e: e.line_no)
        elif not tool_ids and any(entry.obj.get("message", {}).get("content") for entry in group) and (
            group[-1].line_no < latest_group_start
            or any(entry.obj.get("message", {}).get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens") for entry in group)
            or has_terminal_completion([entry.obj for entry in group])
        ):
            boundary = group[-1]
        if boundary is not None:
            boundaries.append(boundary)
            if targets is not None:
                for entry in members:
                    if entry.uuid and boundary.uuid:
                        targets[entry.uuid] = boundary.uuid
    return sorted(boundaries, key=lambda entry: entry.line_no)


def _is_poison(entry: _ParsedEntry) -> bool:
    if not entry.uuid:
        return False
    if entry.text.strip() == "Prompt is too long":
        return True
    return entry.is_synthetic and entry.is_error


def _choose_safe_recovery(entries: list[_ParsedEntry], before_index: int) -> _ParsedEntry | None:
    candidates = entries[:before_index]
    boundaries = _completed_boundaries(candidates)
    if boundaries:
        return boundaries[-1]
    return next((entry for entry in reversed(candidates)
                 if entry.type == "user" and entry.uuid and not entry.is_error), None)


def _tail_reason(entry: _ParsedEntry) -> str:
    if _is_poison(entry):
        return "poisoned_tail"
    if entry.type == "user" or entry.role == "user":
        return "dangling_user_tail"
    if _is_real_assistant(entry) and entry.has_tool_use:
        return "incomplete_tool_use_tail"
    if _is_real_assistant(entry) and not entry.has_text:
        return "empty_assistant_tail"
    return "incomplete_tail"


def _collect_chain_unsafe(
    *,
    by_uuid: dict[str, _ParsedEntry],
    poison_uuids: set[str],
) -> frozenset[str]:
    """Rows whose own ancestor chain holds a poison row or a parent cycle.

    obs-54: the previous version walked every row's chain to the root
    separately, O(rows x depth), which is quadratic on a linear session: 1-2 s
    per call on 4k-row sessions, run on the event loop several times per turn
    (1,276 of 3,323 loop stalls on 2026-10-25). Each walk now stops at the
    first row whose verdict is already known and gives every row on its path
    that verdict, so each row is walked once. The result is the same set
    (checked against the old walk on real session files).
    """
    unsafe: set[str] = set(poison_uuids)
    safe: set[str] = set()
    for uuid_value in by_uuid:
        if uuid_value in unsafe or uuid_value in safe:
            continue
        path: list[str] = []
        on_path: set[str] = set()
        cursor: str | None = uuid_value
        is_unsafe = False
        while cursor:
            if cursor in unsafe:
                is_unsafe = True
                break
            if cursor in safe:
                break
            if cursor in on_path:
                # A parent cycle: every row on the path leads into it.
                is_unsafe = True
                break
            entry = by_uuid.get(cursor)
            if entry is None:
                break
            path.append(cursor)
            on_path.add(cursor)
            cursor = entry.parent_uuid
        (unsafe if is_unsafe else safe).update(path)
    return frozenset(unsafe)


def analyze_session_jsonl(
    *,
    session_id: str,
    cwd: Path,
    projects_root: Path | None = None,
) -> JsonlSessionHealth | None:
    """Analyze a session JSONL and return recovery metadata if available."""
    path = find_session_jsonl(session_id=session_id, cwd=cwd, projects_root=projects_root)
    if path is None:
        return None
    return analyze_jsonl_path(path=path, session_id=session_id)


def _recovered_poison_uuids(
    *,
    entries: list[_ParsedEntry],
    by_uuid: dict[str, _ParsedEntry],
    poison_uuids: set[str],
) -> set[str]:
    """Poison rows the API has already accepted as history (vault-1bc2).

    The real CLI chains the next user row to a synthetic API-error row, so a
    session that went on working after a "Request timed out" has every later
    row as a descendant of that row. A poison row is recovered once a real,
    complete assistant answer descends from it: that answer was produced from
    a prefix containing the poison row, which the CLI resumes and the API has
    cached. Only unrecovered poison rows poison their descendants.
    """
    if not poison_uuids:
        return set()
    targets: dict[str, str] = {}
    _completed_boundaries(entries, targets)
    ancestry: set[str] = set()
    for entry in entries:
        if not (_is_real_assistant(entry) and entry.uuid in targets):
            continue
        seen: set[str] = set()
        cursor = entry.parent_uuid
        while cursor and cursor not in ancestry and cursor not in seen:
            seen.add(cursor)
            ancestry.add(cursor)
            parent = by_uuid.get(cursor)
            cursor = parent.parent_uuid if parent is not None else None
    return poison_uuids & ancestry


# Event-loop stall fix (2026-10-21): the bot re-analyzed whole multi-MB session
# JSONLs several times per turn on the asyncio loop. Memoize by file identity
# (dev, inode, size, mtime_ns), call arguments, and selected runtime policy.
# Any append, rewrite, or runtime-policy change changes the key; a file that
# changes while being read is never cached.
_ANALYSIS_CACHE_MAX = 32
_analysis_cache: "OrderedDict[tuple, JsonlSessionHealth]" = OrderedDict()
_analysis_cache_lock = threading.Lock()


def _file_identity(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def clear_analysis_cache() -> None:
    with _analysis_cache_lock:
        _analysis_cache.clear()


def _hold_if_owned_without_runtime(path: Path) -> None:
    """Never recover a core-owned session as legacy when its runtime record is missing."""
    from contextlib import closing
    from obs_agent.context_jsonl import _projects_root
    from obs_agent.core_door import DoorClosed

    home = _projects_root(None)
    try:
        relative = str(path.resolve().relative_to(home.resolve()))
    except ValueError:
        return
    database = home / "door.db"
    try:
        database.stat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise DoorClosed("cannot determine door ownership without a runtime record") from exc
    try:
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            if not db.execute('PRAGMA user_version').fetchone()[0]:
                return  # poll-only database, not yet initialized by a core
            with path.open('rb') as source:
                start = json.loads(source.readline())
            agent = start.get('agent') if start.get('session') == path.stem else None
            if db.execute('SELECT 1 FROM agent WHERE path=? OR id=?', (relative, agent)).fetchone():
                raise DoorClosed('missing runtime record; the door still owns this conversation')
    except (sqlite3.Error, OSError, ValueError, AttributeError) as exc:
        raise DoorClosed("cannot determine door ownership without a runtime record") from exc


def analyze_jsonl_path(
    *, path: Path, session_id: str | None = None, branch_uuid: str | None = None,
) -> JsonlSessionHealth:
    """Analyze the chain the CLI resumes, or the branch ending at ``branch_uuid``.

    Memoized by file identity; see ``_analysis_cache``.
    """
    from obs_agent import cli_runtime
    from obs_agent.core_door import is_core_binary

    # Takeover always creates a new file. Ordinary legacy files must not
    # depend on either the runtime DB or the existence of the core schema.
    core_running = False
    if is_core_file(path):
        record = cli_runtime.get_record(cli_runtime.runtime_db_path(), session_id or path.stem)
        if record is None:
            _hold_if_owned_without_runtime(path)
        else:
            core_running = is_core_binary(record.cli_path)
    before = _file_identity(path)
    key = (str(path), before, session_id, branch_uuid, core_running) if before is not None else None
    if key is not None:
        with _analysis_cache_lock:
            cached = _analysis_cache.get(key)
            if cached is not None:
                _analysis_cache.move_to_end(key)
                return cached
    health = _analyze_jsonl_path_uncached(path=path, session_id=session_id, branch_uuid=branch_uuid,
                                          core_running=core_running)
    if core_running:
        # The new core goes on from any row by itself (an open call gets a stand-in result), so
        # nothing in its file is cut or recovered for it (obs-137).
        health = replace(
            health,
            first_unsafe_tail_uuid=None,
            first_poison_uuid=None,
            unsafe_uuids=frozenset(),
            complete_message_targets={uuid: uuid for uuid in health.uuid_line_numbers},
        )
    if key is not None and _file_identity(path) == before:
        with _analysis_cache_lock:
            _analysis_cache[key] = health
            _analysis_cache.move_to_end(key)
            while len(_analysis_cache) > _ANALYSIS_CACHE_MAX:
                _analysis_cache.popitem(last=False)
    return health


def _analyze_jsonl_path_uncached(
    *, path: Path, session_id: str | None, branch_uuid: str | None, core_running: bool,
) -> JsonlSessionHealth:
    entries: list[_ParsedEntry] = []
    by_uuid: dict[str, _ParsedEntry] = {}
    uuid_lines: dict[str, int] = {}

    with path.open("rb") as handle:
        for line_no, line in enumerate(handle, 1):
            # Temporary EOF can split a growing row (even a UTF-8 character).
            # Never read its continuation and descendants as separate rows in
            # this snapshot. Only legacy accepts a final row without a newline.
            final = not line.endswith(b"\n")
            if core_running and (final or not line.startswith(b"{")):
                # Even valid rows after a pending batch's first brace aren't
                # committed yet. Never offer one as a reply or fork target.
                break
            try:
                raw = line.rstrip(b"\r\n").decode("utf-8")
            except UnicodeDecodeError:
                if final:
                    break
                raise
            entry = _parse_entry(line_no, raw) if raw.strip() else None
            if entry is not None:
                entries.append(entry)
                if entry.uuid:
                    by_uuid[entry.uuid] = entry
                    uuid_lines[entry.uuid] = entry.line_no
            if final:
                break

    total_entries = len(entries)
    # CLI replay uses the latest copy of a UUID. Keep its original event position
    # for completion/order and original-line provenance, not append-overlay order.
    first_lines: dict[str, int] = {}
    effective: dict[str, _ParsedEntry] = {}
    for entry in entries:
        if entry.uuid:
            first_lines.setdefault(entry.uuid, entry.line_no)
            effective[entry.uuid] = replace(entry, line_no=first_lines[entry.uuid])
    from obs_agent.jsonl_replay import select_replay_entries

    selected = select_replay_entries([(entry.obj, "") for entry in effective.values()], branch_uuid,
                                     require_complete=False)
    active_uuids = {obj["uuid"] for obj, _raw in selected}
    entries = [entry for uid, entry in effective.items() if uid in active_uuids]
    by_uuid = dict(effective)
    uuid_lines = dict(first_lines)
    last_uuid_entry = next((entry for entry in reversed(entries) if entry.uuid), None)
    real_assistant_entries = [entry for entry in entries if _is_real_assistant(entry)]
    last_real_assistant = real_assistant_entries[-1] if real_assistant_entries else None
    all_poison_uuids = {entry.uuid for entry in entries if _is_poison(entry) and entry.uuid}
    recovered_poison_uuids = _recovered_poison_uuids(
        entries=entries, by_uuid=by_uuid, poison_uuids=all_poison_uuids,
    )
    unrecovered_poison_uuids = all_poison_uuids - recovered_poison_uuids
    poison_descendants = _collect_chain_unsafe(by_uuid=by_uuid, poison_uuids=unrecovered_poison_uuids)
    complete_message_targets: dict[str, str] = {}
    complete_assistant_entries = _completed_boundaries(
        [entry for entry in entries if entry.uuid not in poison_descendants], complete_message_targets,
    )
    last_complete_assistant = (
        complete_assistant_entries[-1] if complete_assistant_entries else None
    )

    first_poison: _ParsedEntry | None = None
    last_poison: _ParsedEntry | None = None
    safe_recovery: _ParsedEntry | None = None
    poison_uuids: set[str] = set()
    first_unsafe_tail: _ParsedEntry | None = None
    unsafe_tail_reason: str | None = None

    pending_tool_groups = {entry.obj.get("message", {}).get("id") for entry in entries
                           if entry.has_tool_use and entry.uuid not in complete_message_targets}
    if last_complete_assistant is not None:
        last_complete_index = entries.index(last_complete_assistant)
        for entry in entries[last_complete_index + 1 :]:
            if not entry.uuid or entry.type not in ("assistant", "user"):
                continue
            # Unknown legacy terminal text is preserved, not falsely certified
            # complete or truncated. A declared pending tool group is different.
            if (_is_real_assistant(entry) and entry.has_text and not entry.has_tool_use
                    and entry.obj.get("message", {}).get("id") not in pending_tool_groups):
                continue
            first_unsafe_tail = entry
            unsafe_tail_reason = _tail_reason(entry)
            safe_recovery = last_complete_assistant
            break

    if last_complete_assistant is not None:
        last_complete_index = entries.index(last_complete_assistant)
        poison_search = entries[last_complete_index + 1 :]
    elif last_real_assistant is not None:
        poison_search = entries[entries.index(last_real_assistant) + 1 :]
    else:
        poison_search = entries
    for idx, entry in enumerate(poison_search):
        if not _is_poison(entry):
            continue
        first_poison = first_poison or entry
        last_poison = entry
        if entry.uuid:
            poison_uuids.add(entry.uuid)
        if first_unsafe_tail is None:
            first_unsafe_tail = entry
            unsafe_tail_reason = "poisoned_tail"
        if safe_recovery is None:
            safe_recovery = _choose_safe_recovery(
                entries,
                entries.index(entry) if entry in entries else idx,
            )
    if first_unsafe_tail is not None:
        # Once a run ends without a complete assistant answer, every later UUID
        # is part of a tail that should not be inherited by resumes or forks.
        for entry in entries:
            if entry.uuid and entry.line_no >= first_unsafe_tail.line_no:
                poison_uuids.add(entry.uuid)

    unsafe = _collect_chain_unsafe(by_uuid=by_uuid, poison_uuids=poison_uuids) | frozenset(
        all_poison_uuids
    )
    return JsonlSessionHealth(
        path=path,
        session_id=session_id or path.stem,
        total_entries=total_entries,
        last_uuid=last_uuid_entry.uuid if last_uuid_entry is not None else None,
        last_uuid_line=last_uuid_entry.line_no if last_uuid_entry is not None else None,
        last_real_assistant_uuid=(
            last_real_assistant.uuid if last_real_assistant is not None else None
        ),
        last_real_assistant_line=(
            last_real_assistant.line_no if last_real_assistant is not None else None
        ),
        first_poison_uuid=first_poison.uuid if first_poison is not None else None,
        first_poison_line=first_poison.line_no if first_poison is not None else None,
        last_poison_uuid=last_poison.uuid if last_poison is not None else None,
        last_poison_line=last_poison.line_no if last_poison is not None else None,
        safe_recovery_uuid=safe_recovery.uuid if safe_recovery is not None else None,
        safe_recovery_line=safe_recovery.line_no if safe_recovery is not None else None,
        uuid_line_numbers=MappingProxyType(dict(uuid_lines)),
        unsafe_uuids=unsafe,
        first_unsafe_tail_uuid=(
            first_unsafe_tail.uuid if first_unsafe_tail is not None else None
        ),
        first_unsafe_tail_line=(
            first_unsafe_tail.line_no if first_unsafe_tail is not None else None
        ),
        unsafe_tail_reason=unsafe_tail_reason,
        complete_message_targets=MappingProxyType(complete_message_targets),
        chain_uuids=frozenset(active_uuids),
        recovered_poison_uuids=frozenset(recovered_poison_uuids),
    )


def is_stale_session_head(health: JsonlSessionHealth, head: str | None) -> bool:
    """A session head the pre-vault-1bc2 analyzer clamped before a poison row.

    That analyzer treated every row after a synthetic API-error row as unsafe,
    so session-head refreshes pinned the head before it while the session went
    on working. A safe head that precedes a now-recovered poison row on the
    active chain is such a pin: it is not the agent's latest turn, and resolving
    recovery at it would discard the API-accepted work after it.
    """
    if not head or head not in health.chain_uuids or not health.is_uuid_safe(head):
        return False
    line = health.uuid_line_numbers[head]
    return any(health.uuid_line_numbers[uuid] > line for uuid in health.recovered_poison_uuids)


# Content refusals (obs-52): the API declined the request because of what the
# conversation holds, so a recovery that re-sends the same context is refused
# again (2026-10-25: proc-work trunk, 9 recoveries in 18 minutes, each one
# refused within seconds). The texts are the CLI's and the API's own words.
CONTENT_REFUSAL_MARKERS = (
    ("usage_policy", "violate our Usage Policy"),
    ("cybersecurity_flag", "flagged for possible cybersecurity risk"),
)


def content_refusal_after(health: JsonlSessionHealth, uuid: str | None) -> str | None:
    """The content-refusal kind among the rows after ``uuid`` (a recovery target).

    A row counts when the API ended the turn with ``stop_reason: "refusal"``
    or the CLI wrote an API-error row with one of the refusal texts. Returns
    None when there is none (an ordinary interrupted or failed turn).
    """
    after = health.uuid_line_numbers.get(uuid) if uuid else None
    if after is None:
        return None
    try:
        with health.path.open("r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, 1):
                if line_no <= after or ('"refusal"' not in raw and "isApiErrorMessage" not in raw):
                    continue
                entry = _parse_entry(line_no, raw)
                if entry is None or entry.type != "assistant":
                    continue
                if entry.obj.get("message", {}).get("stop_reason") == "refusal":
                    return "usage_policy"
                if entry.is_error:
                    for kind, marker in CONTENT_REFUSAL_MARKERS:
                        if marker in entry.text:
                            return kind
    except OSError:
        return None
    return None


_ANSWER_STOP_REASONS = frozenset({"end_turn", "tool_use", "max_tokens", "stop_sequence"})


def session_has_own_answer(health: JsonlSessionHealth) -> bool:
    """Whether the session's own CLI wrote at least one complete real answer.

    Rows a fork or recovery copied in keep their original ``sessionId``, so a
    recovery fork that was refused before answering anything has none: it was
    a futile retry of the context it was copied from (obs-52).
    """
    sid = health.session_id
    try:
        with health.path.open("r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, 1):
                if sid not in raw or '"assistant"' not in raw:
                    continue
                entry = _parse_entry(line_no, raw)
                if (entry is not None and entry.obj.get("sessionId") == sid
                        and _is_real_assistant(entry)
                        and entry.obj.get("message", {}).get("stop_reason") in _ANSWER_STOP_REASONS):
                    return True
    except OSError:
        return True  # unknown: do not count it as a futile retry
    return False


def _refusal_streak_path(session_id: str) -> Path:
    root = Path(os.environ.get("OBS_SESSION_REPLAY_PROVENANCE_DIR", "/workspace/runtime/state/session-replay"))
    return root / "refusal-streaks" / f"{session_id}.json"


def recorded_refusal_streak(session_id: str) -> int:
    """Futile refused attempts before this session, as recorded when a
    content-refusal recovery created it (0 when it was not created that way)."""
    try:
        record = json.loads(_refusal_streak_path(session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    futile = record.get("futile_before") if isinstance(record, dict) else None
    return futile if type(futile) is int and futile > 0 else 0


def record_refusal_streak(session_id: str, *, futile_before: int, kind: str, source_session_id: str) -> None:
    """Record, for a recovery fork made because of a content refusal, how many
    futile refused attempts came before it. Written once, next to the fork
    receipts; later work in the source session cannot change it."""
    path = _refusal_streak_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({
        "session_id": session_id, "source_session_id": source_session_id,
        "kind": kind, "futile_before": futile_before,
    }) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def futile_refusal_streak(health: JsonlSessionHealth, uuid: str | None) -> tuple[str | None, int]:
    """(kind, n) for a session whose tail after ``uuid`` is a content refusal (obs-52).

    ``n`` counts the futile attempts in a row that ended here: this session,
    when it was refused before answering anything of its own, plus the ones
    recorded for it when a content-refusal recovery created it. The record is
    written once, at that recovery, so the count survives an OBS restart and
    nothing that happens later in the source session changes it. Any other
    session (a fresh one after /clear, a reply that forks from an earlier
    message, an AgentTask fork) has no record and starts its own count.
    (None, 0) when the tail is not a content refusal.
    """
    kind = content_refusal_after(health, uuid)
    if kind is None:
        return None, 0
    if session_has_own_answer(health):
        return kind, 0
    return kind, 1 + recorded_refusal_streak(health.session_id)


# CACHE-PREFIX WARNING (M5): safe recovery means a complete API message,
# not merely its text row. Grouped tools/results must remain replay-equivalent,
# with side effects reconciled before any retry. Original histories stay intact.
# A break is silent: no error, the API just re-bills the whole conversation.
# Live check: scripts/cache_regression.py recovery recovery_multi poisoned_recovery recovered_poison resumed_poison (docs/cache-proxy-safety.md).
def resolve_safe_jsonl_target(
    *,
    session_id: str,
    cwd: Path,
    preferred_uuid: str | None = None,
    projects_root: Path | None = None,
    source_path: Path | None = None,
) -> SafeJsonlTarget | None:
    """Resolve a preferred UUID to a safe JSONL target.

    If the preferred UUID is already safe, it is returned unchanged. If it is
    missing or belongs to a poisoned tail, the session's recovery boundary is
    returned instead.
    """
    if source_path is not None:
        health = analyze_jsonl_path(path=source_path, session_id=session_id)
    else:
        health = analyze_session_jsonl(
            session_id=session_id,
            cwd=cwd,
            projects_root=projects_root,
        )
    if health is None:
        return None

    if preferred_uuid and health.has_uuid(preferred_uuid) and preferred_uuid not in health.chain_uuids:
        # vault-w0eg: an explicitly requested row on a non-active branch is
        # resolved on its own branch, never moved onto the active chain, also
        # when it is unsafe there (pending tool round, synthetic error): then it
        # recovers to that branch's last safe boundary. A None target makes
        # fork_session_jsonl raise. Only a branch that cannot be analyzed
        # (missing ancestor, parent cycle) falls through to the active chain.
        try:
            branch = analyze_jsonl_path(path=health.path, session_id=health.session_id,
                                        branch_uuid=preferred_uuid)
        except (KeyError, ValueError):
            branch = None
        if branch is not None:
            reason = None
            branch_target = None
            if branch.is_uuid_safe(preferred_uuid):
                branch_target = branch.complete_message_targets.get(preferred_uuid)
            else:
                reason = "preferred_uuid_unsafe"
                if branch.needs_recovery:
                    branch_target = branch.safe_recovery_uuid
            if branch_target is None:
                limit = branch.uuid_line_numbers[preferred_uuid]
                candidates = {value for value in branch.complete_message_targets.values()
                              if branch.uuid_line_numbers[value] <= limit and branch.is_uuid_safe(value)}
                branch_target = max(candidates, key=branch.uuid_line_numbers.get, default=None)
            if reason is None and branch_target != preferred_uuid:
                reason = "complete_message_boundary"
            return SafeJsonlTarget(
                health=health,
                target_uuid=branch_target,
                changed=branch_target != preferred_uuid,
                reason=reason,
                branch_health=branch,
            )

    if preferred_uuid and health.is_uuid_safe(preferred_uuid):
        completed_target = health.complete_message_targets.get(preferred_uuid)
        if completed_target is None:
            limit = health.uuid_line_numbers[preferred_uuid]
            candidates = {value for value in health.complete_message_targets.values()
                          if health.uuid_line_numbers[value] <= limit and health.is_uuid_safe(value)}
            completed_target = max(candidates, key=health.uuid_line_numbers.get, default=None)
        return SafeJsonlTarget(
            health=health,
            target_uuid=completed_target,
            changed=completed_target != preferred_uuid,
            reason="complete_message_boundary" if completed_target != preferred_uuid else None,
        )

    if health.needs_recovery:
        reason = health.unsafe_tail_reason or "unsafe_tail"
        if preferred_uuid and not health.has_uuid(preferred_uuid):
            reason = f"preferred_uuid_missing_{reason}"
        elif preferred_uuid:
            reason = "preferred_uuid_unsafe"
        return SafeJsonlTarget(
            health=health,
            target_uuid=health.safe_recovery_uuid,
            changed=preferred_uuid != health.safe_recovery_uuid,
            reason=reason,
        )

    candidates = {value for value in health.complete_message_targets.values() if health.is_uuid_safe(value)}
    fallback = max(candidates, key=health.uuid_line_numbers.get, default=None)
    reason = None
    if preferred_uuid and preferred_uuid in health.unsafe_uuids:
        reason = "preferred_uuid_unsafe"
    elif preferred_uuid and not health.has_uuid(preferred_uuid):
        reason = "preferred_uuid_missing"
    return SafeJsonlTarget(
        health=health,
        target_uuid=fallback,
        changed=preferred_uuid != fallback,
        reason=reason,
    )
