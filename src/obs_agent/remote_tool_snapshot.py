"""Durable external MCP tool snapshots for the legacy CLI (vault-ogfwp).

CACHE-PREFIX WARNING: tool definitions are the first bytes of the provider's
cache prefix. Key by the CLI session UUID, not prompt text. A transcript fork
inherits its source's snapshot via the same fork provenance as the JSONL copy;
never rewrite transcript rows. A new UUID with no fork provenance starts fresh.
Live check: scripts/cache_regression.py remote_tools (both routes).
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import zlib


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_MCP_RESOURCE_TOOLS = {"ListMcpResourcesTool", "ReadMcpResourceTool"}
_DEFAULT_LOG_DIR = Path(__file__).resolve().parents[2] / ".obs-agent" / "cache-proxy-log"


def _db_path(log_dir=None):
    root = Path(log_dir or os.environ.get("CACHE_PROXY_LOG_DIR", _DEFAULT_LOG_DIR))
    # The supervised Spark proxy has private request logs, but its tool calls
    # run in the same OBS daemon as hosted calls. Share only the snapshot DB.
    if (root == Path("/workspace/runtime/logs/spark-cache-proxy")
            and os.environ.get("SUPERVISOR_PROCESS_NAME") == "spark-cache-proxy"):
        root = _DEFAULT_LOG_DIR
    return root / "remote-tools" / "snapshots.sqlite3"


def is_external_mcp(name: str) -> bool:
    # The in-process OBS SDK server is built and authorized separately.
    return isinstance(name, str) and name.startswith("mcp__") and not name.startswith("mcp__obs-agent__")


def is_mcp_advertisement(name: str) -> bool:
    # The CLI adds these native wrappers only while an MCP server advertises
    # resources. A server disappearing must not move this part of the prefix.
    return name in _MCP_RESOURCE_TOOLS or is_external_mcp(name)


def _dump(value) -> str:
    # Keep field order: reading the snapshot must not re-order tool bytes.
    return json.dumps(value, separators=(",", ":"))


def _capture(tools):
    return {
        "mcp": [t for t in tools if is_mcp_advertisement(t.get("name"))],
        "native_names": [t.get("name") for t in tools if not is_mcp_advertisement(t.get("name"))],
        "native_markers": {t["name"]: [list(t).index("cache_control"), t["cache_control"]]
                           for t in tools if not is_mcp_advertisement(t.get("name"))
                           and "name" in t and "cache_control" in t},
    }


def _schema_constraints(schema):
    if not isinstance(schema, dict):
        return schema
    return {k: v for k, v in schema.items() if k not in {"description", "title"}}


def _compatible(old, current) -> bool:
    old, current = _schema_constraints(old), _schema_constraints(current)
    if old == current:
        return True
    if not isinstance(old, dict) or not isinstance(current, dict):
        return False
    # Prove the common backwards-compatible change: a simple closed object
    # gains optional fields without changing any already-published arguments.
    # No guessing about schema combinators, references or open property sets.
    simple = {"type", "$schema", "properties", "required", "additionalProperties"}
    if old.keys() - simple or current.keys() - simple:
        return False
    if old.get("type") != "object" or old.get("additionalProperties") is not False:
        return False
    if {k: v for k, v in old.items() if k != "properties"} != {k: v for k, v in current.items() if k != "properties"}:
        return False
    before, after = old.get("properties", {}), current.get("properties", {})
    return isinstance(before, dict) and isinstance(after, dict) and all(
        name in after and _schema_constraints(schema) == _schema_constraints(after[name])
        for name, schema in before.items()
    )


def _source_session(session_id):
    root = Path(os.environ.get("OBS_SESSION_REPLAY_PROVENANCE_DIR", "/workspace/runtime/state/session-replay"))
    path = root / "forks" / f"{session_id}.json"
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if record.get("fork_session_id") != session_id:
        raise ValueError("remote tool snapshot fork provenance has a different destination")
    source = record.get("source_session_id") or Path(record.get("source_path", "")).stem
    return source if _UUID.fullmatch(source) else None


def _open_store(path):
    # 0700 directory also protects SQLite's journal and any tool descriptions
    # that happened to include private connection information.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=2)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
            session_id TEXT PRIMARY KEY, tools BLOB NOT NULL,
            blocked TEXT NOT NULL DEFAULT '{}'
        )""")
    except BaseException:
        db.close()
        raise
    return db


def _read(db, session_id):
    return db.execute("SELECT tools, blocked FROM snapshots WHERE session_id=?", (session_id,)).fetchone()


def pin_external_tools(body: dict, session_id: str, *, log_dir=None, legacy_tools=None) -> dict:
    """Record or replay the wire-equivalent external MCP list before route edits."""
    tools = body.get("tools")
    if not _UUID.fullmatch(session_id) or not isinstance(tools, list) or not tools or not body.get("messages"):
        return {}  # tool-less utility calls are not the conversation
    current = _capture(tools)
    status = "pinned"
    with closing(_open_store(_db_path(log_dir))) as db:
        row = _read(db, session_id)
        if row is None:
            seed = None
            ancestor, visited = session_id, set()
            while ancestor and ancestor not in visited:
                visited.add(ancestor)
                prior = _read(db, ancestor)
                if prior is not None:
                    seed, status = prior[0], "inherited"
                    break
                recorded = (legacy_tools(ancestor) if legacy_tools is not None
                            and (ancestor != session_id or len(body["messages"]) > 1) else None)
                if recorded is not None:
                    seed, status = zlib.compress(_dump(_capture(recorded)).encode()), "legacy-warm"
                    break
                ancestor = _source_session(ancestor)
            if seed is None:
                seed = zlib.compress(_dump(current).encode())
                status = "recorded" if len(body["messages"]) == 1 else "recorded-without-prior"
            with db:
                db.execute("INSERT OR IGNORE INTO snapshots(session_id, tools) VALUES (?, ?)", (session_id, seed))
            row = _read(db, session_id)
        frozen = json.loads(zlib.decompress(row[0]))
        live_by_name = {t["name"]: t for t in current["mcp"] if is_external_mcp(t["name"])}
        frozen_by_name = {t["name"]: t for t in frozen["mcp"] if is_external_mcp(t["name"])}
        blocked = {name: "not advertised at the start of this conversation"
                   for name in live_by_name.keys() - frozen_by_name.keys()}
        for name, tool in frozen_by_name.items():
            live = live_by_name.get(name)
            if live is None:
                blocked[name] = "no longer available from its MCP server"
            elif not _compatible(tool.get("input_schema"), live.get("input_schema")):
                blocked[name] = "its MCP server changed the arguments it accepts"
        blocked_json = json.dumps(blocked, sort_keys=True)
        if blocked_json != row[1]:
            with db:
                db.execute("UPDATE snapshots SET blocked=? WHERE session_id=?", (blocked_json, session_id))

    changed = _dump(current["mcp"]) != _dump(frozen["mcp"])
    # A CLI marker can move from a built-in to a newly added external tool or
    # vice versa. Restore placement only when the native tool roster is intact;
    # never hide a deliberate change to native/OBS capabilities or definitions.
    same_native = current["native_names"] == frozen["native_names"]
    restore_markers = (same_native and bool(current["mcp"] or frozen["mcp"])
                       and _dump(current["native_markers"]) != _dump(frozen["native_markers"]))
    if changed or restore_markers:
        native = [t for t in tools if not is_mcp_advertisement(t.get("name"))]
        if restore_markers:
            marks = frozen["native_markers"]
            for i, t in enumerate(native):
                name = t.get("name")
                if name in marks or "cache_control" in t:
                    fields = [(k, v) for k, v in t.items() if k != "cache_control"]
                    if name in marks:
                        pos, value = marks[name]
                        fields.insert(pos, ("cache_control", value))
                    native[i] = dict(fields)
        body["tools"] = sorted(native + frozen["mcp"], key=lambda t: t.get("name", ""))
    return {"status": status, "restored": changed or restore_markers, "blocked_external": len(blocked)}


def external_tool_error(session_id, name) -> str | None:
    """Tell the real CLI not to execute a call against a different contract."""
    if not isinstance(session_id, str) or not _UUID.fullmatch(session_id) or not is_external_mcp(name):
        return None
    path = _db_path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT blocked FROM snapshots WHERE session_id=?", (session_id,)).fetchone()
    reason = json.loads(row[0]).get(name) if row else None
    if reason:
        return f"Cannot call {name}: {reason}. Use another tool or start a fresh conversation to get the current tools."
    return None
