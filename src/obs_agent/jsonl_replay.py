"""Complete active replay selection and append-only CLI ancestry repair.

Call preparation only after disconnect, under the session owner's lock. Original
rows remain untouched; CLI last-UUID-wins overlays change only parentUuid, with
one exception: when the CLI would resume at a different row than the replay
target because of a same-millisecond timestamp tie, the target's overlay also
moves its timestamp 1 ms past the newest row (obs-106). Timestamps never reach
the API, so the replayed request bytes, and the cache, are unchanged.

CACHE-PREFIX WARNING: this decides which JSONL rows a resumed process replays.
The replayed messages must be byte-identical (after proxy normalization) to
what the live session sent, or every wake/resume silently re-bills the whole
conversation. Live check: scripts/cache_regression.py resume_new_proc
parallel_resume ws_resume (docs/cache-proxy-safety.md).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from obs_agent.context_jsonl import find_session_jsonl

logger = logging.getLogger(__name__)

LOADED_SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()



def _torn_tail_start(original: bytes) -> int | None:
    """Offset where a torn final record begins, or None if the file ends cleanly.

    A power cut can leave a transcript ending in a never-flushed record: a run
    of NUL bytes or a half-written JSON line after the last newline (2026-10-21
    10:12Z cut, vault-qjit). Only the FINAL record may be torn; an unparsable
    line in the middle of the file is real damage and still raises.
    """
    stripped = original.rstrip(b"\x00 \t\r\n")
    if not stripped:
        return 0 if original else None
    cut = stripped.rfind(b"\n") + 1
    last = stripped[cut:]
    try:
        json.loads(last.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return cut
    rest = original[len(stripped):]
    if rest.strip(b" \t\r\n"):
        # Complete last record followed by NUL padding: keep its line ending.
        return len(stripped) + (len(rest) - len(rest.lstrip(b" \t\r\n")))
    return None


def _backup_torn_tail(path: Path, tail: bytes) -> Path | None:
    root = Path(os.environ.get("OBS_JSONL_TORN_BACKUP_DIR", "/workspace/runtime/state/jsonl-torn-repair"))
    try:
        root.mkdir(parents=True, exist_ok=True)
        backup = root / f"{path.name}.{hashlib.sha256(tail).hexdigest()[:12]}.torn-tail"
        backup.write_bytes(tail)
        return backup
    except OSError:
        return None


def _decode_complete_lines(original: bytes) -> list[str]:
    """Raw JSONL lines with a torn final record (if any) left out (read-only)."""
    cut = _torn_tail_start(original)
    body = original if cut is None else original[:cut]
    return body.decode("utf-8").split("\n")

def _completion_path(message_id: str) -> Path:
    root = Path(os.environ.get("OBS_SESSION_REPLAY_PROVENANCE_DIR", "/workspace/runtime/state/session-replay"))
    return root / "completions" / (hashlib.sha256(message_id.encode()).hexdigest() + ".json")


def _group_digest(group: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps([(e["uuid"], e["message"]) for e in group],
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def has_terminal_completion(group: list[dict[str, Any]]) -> bool:
    message_id = group[0].get("message", {}).get("id")
    if not isinstance(message_id, str):
        return False
    path = _completion_path(message_id)
    try:
        receipt = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return receipt.get("group_digest") == _group_digest(group)


def record_terminal_completion(
    *, session_id: str, cwd: Path, target_uuid: str | None = None,
    observer: str = "prefix_repro", observer_source_sha256: str | None = None,
) -> dict[str, Any] | None:
    """Record a caller-observed successful SDK Result after eager JSONL flush."""
    path = find_session_jsonl(session_id=session_id, cwd=cwd)
    if path is None:
        return None
    raw = path.read_bytes()
    entries = [(json.loads(line), line) for line in _decode_complete_lines(raw) if line.strip()]
    effective = {e["uuid"]: e for e, _line in entries if e.get("uuid")}
    if target_uuid is None:
        selected = select_replay_entries(entries, require_complete=False)
        target_uuid = next((e["uuid"] for e, _line in reversed(selected) if e.get("type") == "assistant"), None)
    target = effective.get(target_uuid)
    if target is None or target.get("type") != "assistant" or target.get("isApiErrorMessage"):
        return None
    message_id = target.get("message", {}).get("id")
    if not isinstance(message_id, str):
        return None
    group = [e for e in effective.values() if e.get("type") == "assistant" and e.get("message", {}).get("id") == message_id]
    if any(b.get("type") == "tool_use" for e in group for b in e["message"].get("content", []) if isinstance(b, dict)):
        return None
    receipt = {"session_id": session_id, "source_path": str(path), "target_uuid": target_uuid,
               "message_id": message_id, "group_digest": _group_digest(group),
               "prefix_bytes": len(raw), "prefix_sha256": hashlib.sha256(raw).hexdigest(),
               "observed": "successful_sdk_terminal_result_after_eager_flush",
               "observer": observer, "observer_source_sha256": observer_source_sha256,
               "replay_source_sha256": LOADED_SOURCE_SHA256}
    dest = _completion_path(message_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_suffix(f".{os.getpid()}.new")
    temporary.write_text(json.dumps(receipt, indent=2) + "\n")
    temporary.replace(dest)
    return receipt


# obs-97: synthetic API-error rows (e.g. Usage Policy refusals) timestamped at or
# after this instant are repaired across instead of freezing the history before
# them. Unset or unparsable keeps the opaque policy for every session.
# Set it to the instant the OBS process carrying this code starts (and reset it
# after any fallback or rollback to an older release): a session whose error
# rows predate it may already have been resumed under the opaque policy, so its
# cached prefix lacks the parallel siblings and relinking it would cost one
# cache miss. Error rows after the epoch are normally first resumed by this
# code; an older process still running at the epoch, or a later fallback, costs
# at most one miss per affected session. See docs/cache-proxy-safety.md.
REFUSAL_REPAIR_SINCE_ENV = "OBS_REPLAY_REFUSAL_REPAIR_SINCE"


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None  # ambiguous local time: treat as unset rather than guess
    return parsed.astimezone(timezone.utc)


def _refusal_damage_repairable(selected: list[tuple[dict[str, Any], str]], invalid_groups: set) -> bool:
    since = _parse_utc(os.environ.get(REFUSAL_REPAIR_SINCE_ENV, ""))
    if since is None or not invalid_groups:
        return False
    for entry, _raw in selected:
        group = entry.get("message", {}).get("id") or entry["uuid"]
        if group not in invalid_groups:
            continue
        synthetic = entry.get("isApiErrorMessage") or entry.get("message", {}).get("model") == "<synthetic>"
        has_tool_use = any(isinstance(block, dict) and block.get("type") == "tool_use"
                           for block in entry.get("message", {}).get("content", []) or [])
        # An unanswered tool_use is real damage the CLI may have resumed around
        # differently; only pure synthetic error rows are transparent.
        if not synthetic or has_tool_use:
            return False
        stamp = _parse_utc(entry.get("timestamp"))
        if stamp is None or stamp < since:
            return False
    return True


LEGACY_REPLAY_ERRORS = (
    "Selected replay contains an incomplete tool round",
    "Selected replay contains a synthetic API-error row",
)


_REPLAY_ROW_TYPES = ("user", "assistant", "system", "progress", "attachment")


def _default_replay_target(effective: dict[str, dict[str, Any]]) -> str | None:
    """OBS's resume target: the newest row, a timestamp tie going to the later row.

    ``effective`` maps uuid -> row in first-occurrence order (last row wins), as
    the CLI's own reader builds it.
    """
    order = {uid: index for index, uid in enumerate(effective)}
    rows = [e for e in effective.values() if not e.get("isSidechain") and e.get("type") in _REPLAY_ROW_TYPES]
    if not rows:
        return None
    return max(rows, key=lambda e: (e.get("timestamp", ""), order[e["uuid"]]))["uuid"]


def _timestamp_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(round(parsed.timestamp() * 1000))


def _ms_timestamp(ms: int) -> str:
    moment = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def _cli_resume_pick(effective: dict[str, dict[str, Any]]) -> str | None:
    """The row the bundled CLI (2.1.59) resumes from on ``--resume <session>``.

    Its loader sorts every non-sidechain row by ``new Date(timestamp)`` newest
    first and takes the first; JS sort is stable, so on a millisecond tie the
    row met FIRST in the file wins (Map insertion order, last row's value). OBS
    picks the later row on a tie. They disagree when a turn's final message is
    written as a thinking row and a text row with the same millisecond: the CLI
    then resumes at the thinking row, drops it as orphaned thinking, finds the
    turn ending on a tool_result, appends "Continue from where you left off."
    and records the synthetic "No response requested." (obs-106, 2026-12-03).
    """
    best_uuid, best_ms = None, None
    for uid, entry in effective.items():
        if entry.get("isSidechain") or entry.get("type") not in _REPLAY_ROW_TYPES:
            continue
        ms = _timestamp_ms(entry.get("timestamp"))
        if ms is None:
            continue
        if best_ms is None or ms > best_ms:
            best_uuid, best_ms = uid, ms
    return best_uuid


def select_replay_entries(
    entries: list[tuple[dict[str, Any], str]], target_uuid: str | None = None,
    *, require_complete: bool = True,
) -> list[tuple[dict[str, Any], str]]:
    # Dict replacement keeps the first occurrence's order and latest replay map.
    effective = {e["uuid"]: (e, raw) for e, raw in entries
                 if e.get("uuid")}
    if not effective:
        return []
    order = {uid: index for index, uid in enumerate(effective)}
    if target_uuid is None:
        target_uuid = _default_replay_target({uid: e for uid, (e, _raw) in effective.items()})
        if target_uuid is None:
            return []
    if target_uuid not in effective:
        raise KeyError(f"Replay target missing: {target_uuid}")
    chosen: set[str] = set()
    cursor = target_uuid
    while cursor:
        if cursor in chosen:
            raise ValueError(f"Replay parent cycle: {cursor}")
        chosen.add(cursor)
        if cursor not in effective:
            raise KeyError(f"Replay ancestor missing: {cursor}")
        cursor = effective[cursor][0].get("parentUuid")
    cutoff = order[target_uuid]
    message_ids = {effective[u][0].get("message", {}).get("id") for u in chosen
                   if effective[u][0].get("type") == "assistant"}
    message_ids.discard(None)
    tool_ids: set[str] = set()
    for uid, (entry, _raw) in effective.items():
        if order[uid] > cutoff or entry.get("isSidechain"):
            continue
        if entry.get("type") == "assistant" and entry.get("message", {}).get("id") in message_ids:
            chosen.add(uid)
            for block in entry.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_ids.add(block["id"])
    candidates: dict[str, list[str]] = {tool_id: [] for tool_id in tool_ids}
    for uid, (entry, _raw) in effective.items():
        content = entry.get("message", {}).get("content", [])
        if order[uid] <= cutoff and not entry.get("isSidechain") and entry.get("type") == "user" and isinstance(content, list):
            for block in content:
                tool_id = block.get("tool_use_id") if isinstance(block, dict) and block.get("type") == "tool_result" else None
                if tool_id in candidates:
                    candidates[tool_id].append(uid)
    for tool_id, matches in candidates.items():
        on_branch = [uid for uid in matches if uid in chosen]
        if len(on_branch) == 1:
            chosen.add(on_branch[0])
        elif len(on_branch) > 1 or len(matches) > 1:
            raise ValueError(f"Ambiguous replay tool-result branches: {tool_id}")
        elif matches:
            chosen.add(matches[0])
    selected = [item for uid, item in effective.items() if uid in chosen]
    result_ids = {block.get("tool_use_id") for entry, _raw in selected
                  for block in entry.get("message", {}).get("content", [])
                  if isinstance(block, dict) and block.get("type") == "tool_result"}
    if require_complete and not tool_ids <= result_ids:
        raise ValueError("Selected replay contains an incomplete tool round")
    if require_complete and any(entry.get("isApiErrorMessage") or entry.get("message", {}).get("model") == "<synthetic>"
           for entry, _raw in selected):
        raise ValueError("Selected replay contains a synthetic API-error row")
    return selected


def prepare_session_replay(
    *, session_id: str, cwd: Path, source_path: Path | None = None,
    target_uuid: str | None = None, projects_root: Path | None = None,
) -> dict[str, Any] | None:
    """Append minimal parent-only overlays; healthy maps are bytewise no-ops."""
    path = source_path or find_session_jsonl(session_id=session_id, cwd=cwd, projects_root=projects_root)
    if path is None:
        return None
    with path.open("r+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        original = handle.read()
        torn_at = _torn_tail_start(original)
        if torn_at is not None:
            # Treat a torn final record as end of file: back it up, cut it off
            # under the owner lock, and continue. The CLI could not use those
            # bytes, and appending overlays after them would bury garbage
            # mid-file (vault-qjit).
            backup = _backup_torn_tail(path, original[torn_at:])
            logger.warning(
                "[jsonl_replay] torn final record truncated session=%s path=%s torn_bytes=%d backup=%s",
                session_id, path, len(original) - torn_at, backup,
            )
            handle.truncate(torn_at)
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            original = handle.read()
        raw_lines = original.decode("utf-8").split("\n")
        entries = [(json.loads(raw), raw) for raw in raw_lines if raw.strip()]
        effective_lines = {}
        first_originals = {}
        for index, raw in enumerate(raw_lines, 1):
            if raw.strip():
                uid = json.loads(raw).get("uuid")
                effective_lines[uid] = index
                first_originals.setdefault(uid, (index, raw))
        legacy_boundary = -1
        repair_limit = None
        legacy_error = None
        transparent: set[str] = set()
        try:
            selected = select_replay_entries(entries, target_uuid)
        except ValueError as exc:
            if str(exc) not in LEGACY_REPLAY_ERRORS:
                raise
            from obs_agent.jsonl_health import analyze_jsonl_path

            health = analyze_jsonl_path(path=path, session_id=session_id)
            if health.needs_recovery:
                raise
            # An explicit target (recovery fork) must itself be a health-confirmed
            # complete boundary; inherited damage behind it stays opaque.
            if target_uuid is not None and target_uuid not in set(health.complete_message_targets.values()):
                raise
            selected = select_replay_entries(entries, target_uuid, require_complete=False)
            result_ids = {block.get("tool_use_id") for entry, _raw in selected
                          for block in entry.get("message", {}).get("content", [])
                          if isinstance(block, dict) and block.get("type") == "tool_result"}
            invalid_groups = {
                entry.get("message", {}).get("id") or entry["uuid"]
                for entry, _raw in selected
                if entry.get("isApiErrorMessage") or entry.get("message", {}).get("model") == "<synthetic>"
                or any(isinstance(block, dict) and block.get("type") == "tool_use"
                       and block.get("id") not in result_ids
                       for block in entry.get("message", {}).get("content", []))
            }
            legacy_boundary = max(index for index, (entry, _raw) in enumerate(selected)
                                  if (entry.get("message", {}).get("id") or entry["uuid"]) in invalid_groups)
            if _refusal_damage_repairable(selected, invalid_groups):
                # obs-97: the only damage is synthetic API-error rows (Usage Policy
                # refusals and similar) created after the repair epoch, so no
                # process has resumed past them under the opaque policy. The live
                # CLI kept the parallel siblings before them; the chain-only reader
                # drops them unless the whole history is relinked, and the first
                # resume then misses the cache from the first parallel batch on.
                transparent = set(invalid_groups) | {
                    entry.get("message", {}).get("id") or entry["uuid"]
                    for entry, _raw in selected
                    if entry.get("type") == "assistant" and entry.get("message", {}).get("stop_reason") == "refusal"
                }
                legacy_boundary = -1
            # Already-inherited legacy damage is opaque: do not relink, remove or
            # fabricate it. Only a later healthy, complete suffix may be repaired.
            # Unknown terminal text is preserved by health, not certified complete.
            # Leave that entire tail opaque rather than reparent any of its rows.
            repair_limit = next((index for index, (entry, _raw) in enumerate(selected)
                                 if index > legacy_boundary and entry.get("type") == "assistant"
                                 and (entry.get("message", {}).get("id") or entry["uuid"]) not in transparent
                                 and entry["uuid"] not in health.complete_message_targets), len(selected))
            suffix = selected[legacy_boundary + 1:repair_limit]
            if suffix and not any(entry["uuid"] in health.complete_message_targets for entry, _raw in suffix):
                raise
            suffix_results = {block.get("tool_use_id") for entry, _raw in suffix
                              for block in entry.get("message", {}).get("content", [])
                              if isinstance(block, dict) and block.get("type") == "tool_result"}
            if any(((entry.get("isApiErrorMessage") or entry.get("message", {}).get("model") == "<synthetic>")
                    and (entry.get("message", {}).get("id") or entry["uuid"]) not in transparent)
                   or any(isinstance(block, dict) and block.get("type") == "tool_use"
                          and block.get("id") not in suffix_results
                          for block in entry.get("message", {}).get("content", []))
                   for entry, _raw in suffix):
                raise
            legacy_error = str(exc)
        overlays = []
        manifest = []
        parent = None
        for index, (entry, raw) in enumerate(selected):
            if index <= legacy_boundary or (repair_limit is not None and index >= repair_limit):
                continue
            if legacy_boundary >= 0 and index == legacy_boundary + 1:
                parent = entry.get("parentUuid")
            if entry.get("parentUuid") != parent:
                patched = dict(entry)
                patched["parentUuid"] = parent
                overlays.append(json.dumps(patched, ensure_ascii=False, separators=(",", ":")))
                first_line, first_raw = first_originals[entry["uuid"]]
                manifest.append({"uuid": entry["uuid"], "original_event_line": first_line,
                                 "original_event_sha256": hashlib.sha256(first_raw.encode()).hexdigest(),
                                 "effective_prior_line": effective_lines[entry["uuid"]],
                                 "effective_prior_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                                 "old_parent": entry.get("parentUuid"), "new_parent": parent,
                                 "payload_sha256": hashlib.sha256(json.dumps(entry.get("message"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()})
            parent = entry["uuid"]
        # obs-106: make the CLI resume at the same row OBS selected. Simulate the
        # CLI's pick over the rows as they will read after the overlays above.
        effective_after: dict[str, dict[str, Any]] = {}
        for entry, _raw in entries:
            if entry.get("uuid"):
                effective_after[entry["uuid"]] = entry
        overlay_index: dict[str, int] = {}
        for index, line in enumerate(overlays):
            patched_entry = json.loads(line)
            effective_after[patched_entry["uuid"]] = patched_entry
            overlay_index[patched_entry["uuid"]] = index
        terminal_uuid = target_uuid or _default_replay_target(effective_after)
        cli_pick = _cli_resume_pick(effective_after)
        if terminal_uuid is not None and cli_pick is not None and cli_pick != terminal_uuid \
                and terminal_uuid in effective_after:
            newest_ms = max(ms for ms in (_timestamp_ms(e.get("timestamp")) for e in effective_after.values()
                                          if not e.get("isSidechain") and e.get("type") in _REPLAY_ROW_TYPES)
                            if ms is not None)
            nudged = dict(effective_after[terminal_uuid])
            old_timestamp = nudged.get("timestamp")
            nudged["timestamp"] = _ms_timestamp(newest_ms + 1)
            line = json.dumps(nudged, ensure_ascii=False, separators=(",", ":"))
            if terminal_uuid in overlay_index:
                overlays[overlay_index[terminal_uuid]] = line
                for item in manifest:
                    if item["uuid"] == terminal_uuid:
                        item.update({"timestamp_nudge": {"old": old_timestamp, "new": nudged["timestamp"],
                                                         "cli_pick_before": cli_pick}})
            else:
                first_line, first_raw = first_originals[terminal_uuid]
                prior_raw = next(raw for entry, raw in reversed(entries) if entry.get("uuid") == terminal_uuid)
                overlays.append(line)
                manifest.append({"uuid": terminal_uuid, "original_event_line": first_line,
                                 "original_event_sha256": hashlib.sha256(first_raw.encode()).hexdigest(),
                                 "effective_prior_line": effective_lines[terminal_uuid],
                                 "effective_prior_sha256": hashlib.sha256(prior_raw.encode()).hexdigest(),
                                 "old_parent": nudged.get("parentUuid"), "new_parent": nudged.get("parentUuid"),
                                 "payload_sha256": hashlib.sha256(json.dumps(nudged.get("message"), sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                                 "timestamp_nudge": {"old": old_timestamp, "new": nudged["timestamp"],
                                                     "cli_pick_before": cli_pick}})
            logger.info("[jsonl_replay] resume tie session=%s cli_pick=%s target=%s timestamp %s -> %s",
                        session_id, cli_pick, terminal_uuid, old_timestamp, nudged["timestamp"])
        prefix_sha = hashlib.sha256(original).hexdigest()
        loaded_sources = {"jsonl_replay": LOADED_SOURCE_SHA256}
        for name in ("jsonl_health", "jsonl_fork"):
            module = sys.modules.get(f"obs_agent.{name}")
            if module is not None:
                loaded_sources[name] = getattr(module, "LOADED_SOURCE_SHA256", "not-fingerprinted")
        result = {"session_id": session_id, "state": "no-op" if not overlays else "prepared_intent",
                  "loaded_sources": loaded_sources,
                  "path": str(path), "prefix_bytes": len(original),
                  "prefix_sha256": prefix_sha, "selected_uuids": [e["uuid"] for e, _raw in selected],
                  "overlays": manifest, "overlay_count": len(overlays),
                  "refusal_repair": None if not transparent else {
                      "transparent_groups": sorted(transparent), "validation_error": legacy_error,
                      "policy": "synthetic_error_rows_after_epoch_relinked_whole_history",
                  },
                  "legacy_prefix": None if legacy_boundary < 0 else {
                      "boundary_uuid": selected[legacy_boundary][0]["uuid"],
                      "selected_entries_preserved": legacy_boundary + 1,
                      "unconfirmed_tail_entries_preserved": len(selected) - repair_limit,
                      "validation_error": legacy_error,
                      "policy": "opaque_original_ancestry_preserved_complete_suffix_only",
                  }}
        if not overlays:
            return result
        provenance = Path(os.environ.get("OBS_SESSION_REPLAY_PROVENANCE_DIR", "/workspace/runtime/state/session-replay")) / session_id
        provenance.mkdir(parents=True, exist_ok=True)
        receipt = provenance / f"{prefix_sha}.json"
        receipt.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        handle.seek(0)
        if handle.read() != original:
            raise RuntimeError("JSONL changed during disconnected replay preparation")
        handle.seek(0, os.SEEK_END)
        payload = (("" if original.endswith(b"\n") else "\n") + "\n".join(overlays) + "\n").encode()
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
        handle.seek(0)
        if handle.read(len(original)) != original:
            raise RuntimeError("Original JSONL prefix changed after append-only preparation")
        result.update({"state": "applied", "appended_bytes": len(payload),
                       "appended_sha256": hashlib.sha256(payload).hexdigest(),
                       "prefix_verified_after": True, "manifest_path": str(receipt)})
        temporary = receipt.with_suffix(f".{os.getpid()}.new")
        temporary.write_text(json.dumps(result, indent=2) + "\n")
        temporary.replace(receipt)
        return result
