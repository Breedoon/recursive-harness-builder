"""External control channel: do from bash what an agent does with its tools (bead vault-h667).

Daniel 2026-10-15: "be able to run a bash command and that bash command basically doing well the
same things as what an agent can do like a message some agent can create a new agent, create a
new tree ... ideally you know it is triggerable externally". Used by deterministic jobs (a failing
cron, an error monitor, the reflection watcher) to wake or launch agents without an agent in the
loop.

Design
------
* **Transport:** one Unix-domain socket owned by the running bot, ``{OBS_CONTROL_DIR}/control.sock``
  (default ``/workspace/runtime/state/obs-control``). There is no TCP listener, so nothing off this
  host can reach it; remote callers SSH into the ``obs-test`` container and run the CLI there.
* **Authentication:** the directory is 0700 and the socket 0600; the server additionally checks the
  peer's uid with ``SO_PEERCRED`` (must equal the bot's uid) and a random token in
  ``{OBS_CONTROL_DIR}/token`` (0600, regenerated at every bot start). A request that fails either
  check is refused and audited.
* **Same code paths as the agent tools:** ``message`` calls the SendInboxMessage handler and
  ``launch`` calls the AgentTask handler built by ``tools.create_obs_tools`` — so the cold-cache
  guard (vault-vokl), the start-step check (vault-a6qm), lineage, team registration, Telegram
  topics and session_source model rules all apply exactly as for an agent. ``launch`` runs as if
  the named PARENT agent had called AgentTask; forking a parent whose cache has gone cold is
  refused like any cold wake unless ``allow_cold_wake`` is set. ``new-tree`` creates a new root
  tree as a new topic in an EXISTING group chat (``--chat`` id or chat-registry name; never a new
  chat), the same way a person starting a topic does (``new_trunk`` bootstrap; default new-chat
  hooks unless ``--hooks``), with AgentTask launch parity (prompt_file, model, effort, env), and
  returns the new root's root_team_key/agent_name and link (obs-15.5, ops-61, ops-1.11.6).
  Agents reach the same path with ``AgentTask(new_tree_chat=...)``.
* **Identity:** every request names its caller (``--as NAME``); messages are sent from
  ``external:NAME`` and launched prompts start with an ``[external trigger: NAME]`` line.
* **Audit:** every request, accepted or refused, is appended to ``{OBS_CONTROL_DIR}/audit.jsonl``.
* **Idempotency:** an optional ``idempotency_key`` returns the earlier result for a repeated key
  (in memory; cleared by a bot restart).

CLI: ``python -m obs_agent.control {ping|message|launch|new-tree} ...`` (wrapper
``/workspace/runtime/bin/obs-agentctl``). Exit 0 = done, 1 = refused or failed (reason printed),
2 = could not reach or authenticate to the running bot.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import errno
import fcntl
import hmac
import json
import os
import re
import secrets
import socket
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

MAX_REQUEST_BYTES = 1024 * 1024
OPS = ("ping", "message", "launch", "stop", "new_tree", "agent_tools", "agent_tool", "idle_reset")
_CALLER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


PRODUCTION_DIR = Path("/workspace/runtime/state/obs-control")


def control_dir() -> Path:
    # External CLI clients still reach production by default.
    return Path(os.environ.get("OBS_CONTROL_DIR") or PRODUCTION_DIR)


def _production_daemon() -> bool:
    # A load trial can inherit the production environment, even the Supervisor name.
    # Only the actual telegram_main child of the supervised wrapper owns this path.
    if os.environ.get("SUPERVISOR_PROCESS_NAME") != "obs-telegram-prod":
        return False
    parent = Path("/proc") / str(os.getppid())
    try:
        return (
            Path("/proc/self/cmdline").read_bytes().split(b"\0")[1:4]
            == [b"-m", b"obs_agent.telegram_main", b"--prod"]
            and parent.joinpath("cmdline").read_bytes().split(b"\0")[1:2]
            == [b"/workspace/runtime/bin/obs-telegram-prod-wrapper.sh"]
            and b"PPid:\t1" in parent.joinpath("status").read_bytes().splitlines()
            and Path("/proc/1/comm").read_text().strip() == "supervisord"
        )
    except OSError:
        return False


def daemon_control_dir() -> Path | None:
    """Test daemons opt in with a private directory, never the live one."""
    if not os.environ.get("OBS_CONTROL_DIR"):
        return PRODUCTION_DIR if _production_daemon() else None
    directory = control_dir().resolve()
    production = PRODUCTION_DIR.resolve()
    if directory.is_relative_to(production) or (directory.exists() and production.exists() and directory.samefile(production)):
        return production if directory == production and _production_daemon() else None
    return directory


def socket_path() -> Path:
    return control_dir() / "control.sock"


def token_path() -> Path:
    return control_dir() / "token"


def audit_path() -> Path:
    directory = daemon_control_dir()
    if directory is None:
        raise PermissionError("control audit requires a private OBS_CONTROL_DIR outside production")
    return directory / "audit.jsonl"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _audit(entry: dict[str, Any]) -> None:
    try:
        with audit_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": _now(), **entry}, ensure_ascii=True) + "\n")
    except OSError:
        pass


def _audit_durable(entry: dict[str, Any]) -> None:
    with audit_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": _now(), **entry}, ensure_ascii=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid
    except OSError:
        return None


def validate_request(request: Any) -> str | None:
    """Return an error for a malformed request, None when it may be dispatched."""
    if not isinstance(request, dict):
        return "request must be a JSON object"
    op = request.get("op")
    if op not in OPS:
        return f"unknown op {op!r}; expected one of {', '.join(OPS)}"
    caller = str(request.get("caller") or "").strip().lower()
    if not _CALLER_RE.fullmatch(caller):
        return "caller is required (lowercase letters, digits, . _ -; max 64)"
    args = request.get("args") or {}
    if not isinstance(args, dict):
        return "args must be an object"
    required = {
        "message": ("team_name", "recipient", "content"),
        "launch": ("parent_team", "parent_agent", "display_name"),
        "stop": ("parent_team", "parent_agent", "team_name", "agent_name", "expected_task_id", "expected_launch_parent_message_id"),
        "new_tree": ("title",),
        "agent_tools": ("team_name", "agent_name", "agent_token"),
        "agent_tool": ("team_name", "agent_name", "agent_token", "tool"),
        "idle_reset": ("team_name", "agent_name", "chat_id", "thread_id"),
    }.get(op, ())
    # A stop's generation may be null: a launch whose parent confirmation never
    # reached Telegram has no launch message id (obs-54). It must still be given.
    nullable = {"expected_launch_parent_message_id"} if op == "stop" else set()
    missing = [
        key for key in required
        if not (key in nullable and key in args and args[key] is None)
        and not str(args.get(key) or "").strip()
    ]
    if missing:
        return f"{op} needs {', '.join(missing)}"
    if op == "idle_reset":
        if type(args.get("chat_id")) is not int or type(args.get("thread_id")) is not int:
            return "idle_reset needs integer chat_id and thread_id"
        if type(args.get("apply", False)) is not bool:
            return "idle_reset apply must be a boolean"
        if args.get("apply") and any(not args.get(k) for k in ("expected_session", "expected_head", "expected_revision")):
            return "idle_reset apply needs expected_session, expected_head and expected_revision"
    if op in ("launch", "new_tree") and not (
        str(args.get("prompt") or "").strip() or str(args.get("prompt_file") or "").strip()
    ):
        return f"{'new-tree' if op == 'new_tree' else op} needs prompt or prompt_file"
    return None


class ControlServer:
    """The bot-side listener. ``dispatch`` does the work; this class only authenticates."""

    def __init__(self, dispatch: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]):
        self._dispatch = dispatch
        self._server: asyncio.AbstractServer | None = None
        self._token = ""
        self._owner_fd: int | None = None
        self._results: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        directory = daemon_control_dir()
        if directory is None:
            raise PermissionError("a non-production OBS listener requires a private OBS_CONTROL_DIR")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "control.sock"
        owner = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Serialize stale recovery and bind, including the bound-but-not-listening window.
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.exists() or path.is_symlink():
                previous = path.lstat()
                if not stat.S_ISSOCK(previous.st_mode):
                    raise FileExistsError(f"not a control socket: {path}")
                # Older daemons don't take the lock. A bound socket can refuse connections
                # before listen(), so on Linux also rule out a live kernel owner.
                with Path("/proc/net/unix").open(errors="surrogateescape") as entries:
                    if any(line.rstrip("\n").split(maxsplit=7)[7:] == [str(path)] for line in entries):
                        raise OSError(errno.EADDRINUSE, "control socket owned", str(path))
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.setblocking(False)
                    if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
                        raise OSError(errno.EADDRINUSE, "control socket in use", str(path))
                if not os.path.samestat(previous, path.lstat()):
                    raise FileExistsError(f"control socket changed: {path}")
                path.unlink()
            os.fchmod(owner, 0o700)
            # asyncio's path= unlinks existing sockets. Bind ourselves so a conflict fails.
            listener = socket.socket(socket.AF_UNIX)
            try:
                listener.bind(str(path))
                os.chmod(path, 0o600)
                server = await asyncio.start_unix_server(self._handle, sock=listener, limit=MAX_REQUEST_BYTES)
            except BaseException:
                listener.close()
                raise
            try:
                self._token = secrets.token_hex(32)
                with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
                    tmp.write(self._token)
                os.replace(tmp.name, directory / "token")
            except BaseException:
                server.close()
                raise
        except BaseException:
            os.close(owner)
            raise
        self._server = server
        self._owner_fd = owner

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            if self._owner_fd is not None:
                os.close(self._owner_fd)
                self._owner_fd = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await self._respond(reader, writer)
        except Exception as exc:  # never let one bad client hurt the bot
            response = {"ok": False, "error": f"control server error: {type(exc).__name__}: {exc}"}
        try:
            writer.write((json.dumps(response, ensure_ascii=True, default=str) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()

    async def _respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> dict[str, Any]:
        uid = _peer_uid(writer)
        line = await asyncio.wait_for(reader.readline(), timeout=30)
        try:
            request = json.loads(line.decode("utf-8") or "null")
        except ValueError:
            request = None
        op = request.get("op") if isinstance(request, dict) else None
        caller = str(request.get("caller") or "") if isinstance(request, dict) else ""
        if uid != os.getuid():
            _audit({"op": op, "caller": caller, "peer_uid": uid, "outcome": "refused", "reason": "peer uid"})
            return {"ok": False, "auth": False, "error": "refused: caller is not the OBS user"}
        token = str(request.get("token") or "") if isinstance(request, dict) else ""
        if not self._token or not hmac.compare_digest(token, self._token):
            _audit({"op": op, "caller": caller, "peer_uid": uid, "outcome": "refused", "reason": "token"})
            return {"ok": False, "auth": False, "error": "refused: missing or wrong control token"}
        problem = validate_request(request)
        if problem:
            _audit({"op": op, "caller": caller, "outcome": "invalid", "reason": problem})
            return {"ok": False, "error": problem}
        caller = caller.strip().lower()
        args = dict(request.get("args") or {})
        key = str(request.get("idempotency_key") or "").strip()
        # Reset checks are live observations, never a cached acknowledgement.
        if key and op not in ("stop", "idle_reset") and key in self._results:
            _audit({"op": op, "caller": caller, "idempotency_key": key, "outcome": "replayed"})
            return {**self._results[key], "replayed": True}
        if op == "idle_reset":
            reset_request_id = secrets.token_hex(16)
            intent = {"op": op, "caller": caller, "request_id": reset_request_id, "outcome": "intent",
                      "target": {k: args.get(k) for k in ("team_name", "agent_name", "chat_id", "thread_id", "expected_session", "expected_head", "expected_revision", "apply")}}
            try:
                _audit_durable(intent)
            except OSError:
                return {"ok": False, "error": "reset refused: audit unavailable"}
        if op == "ping":
            result: dict[str, Any] = {"ok": True, "pong": True, "pid": os.getpid()}
        else:
            if key and op in ("launch", "new_tree"):
                args["_idempotency_key"] = key  # vault-6dmhk.1: persisted with the launch attempt
            if op == "idle_reset":
                try:
                    result = await self._dispatch(op, caller, args)
                except Exception:
                    result = {"ok": False, "error": "reset failed; inspect route before retrying", "state_unknown": True}
            else:
                result = await self._dispatch(op, caller, args)
        if key and op not in ("stop", "idle_reset"):
            self._results[key] = result
        if op == "idle_reset":
            try:
                _audit_durable({"op": op, "caller": caller, "request_id": reset_request_id,
                                "outcome": _audit_outcome(result), "reset": bool(result.get("reset")),
                                "reason": str(result.get("error") or "")[:300]})
            except OSError:
                return {"ok": False, "error": "reset outcome audit failed; inspect route before retrying", "state_unknown": True}
            return result
        _audit({
            "op": op, "caller": caller, "idempotency_key": key or None,
            "outcome": _audit_outcome(result),
            "target": {k: args.get(k) for k in ("team_name", "recipient", "parent_team", "parent_agent", "title",
                                                 "agent_name", "tool", "chat_id", "thread_id", "expected_session", "expected_head", "expected_revision", "apply")
                       if args.get(k)},
            "detail": str(result.get("error") or result.get("text") or "")[:300],
        })
        return result


def _audit_outcome(result: dict[str, Any]) -> str:
    """ok / cold_blocked (cold-cache guard refusal, vault-vokl) / failed (ops-1.11.13).

    "refused" stays reserved for authentication failures.
    """
    if result.get("ok"):
        return "ok"
    nested = result.get("result") if isinstance(result.get("result"), dict) else {}
    if result.get("cold") or nested.get("outcome") == "cold_blocked":
        return "cold_blocked"
    return "failed"


def tool_result_to_control(result: dict[str, Any]) -> dict[str, Any]:
    """Map an agent tool result (content/tool_use_result/is_error) onto the control response."""
    texts = [item.get("text", "") for item in (result.get("content") or []) if isinstance(item, dict)]
    text = "\n".join(t for t in texts if t)
    failed = bool(result.get("is_error") or result.get("isError"))
    out: dict[str, Any] = {"ok": not failed, "text": text}
    if isinstance(result.get("tool_use_result"), dict):
        out["result"] = result["tool_use_result"]
    if failed:
        out["error"] = text or "failed"
    return out


# --------------------------------------------------------------------------------------- client

def send_request(op: str, caller: str, args: dict[str, Any], *, idempotency_key: str | None = None,
                 timeout: float = 120.0) -> tuple[int, dict[str, Any]]:
    try:
        token = token_path().read_text(encoding="utf-8").strip()
    except OSError as exc:
        return 2, {"ok": False, "error": f"cannot read control token ({exc}); is OBS running here?"}
    # obs-76.3: the calling agent's own identity, from the env OBS gives every agent's shell, so the
    # server can apply the R38 gate to a recording-marked agent's control calls too.
    team, agent = os.environ.get("CLAUDE_CODE_TEAM_NAME", "").strip(), os.environ.get("CLAUDE_CODE_AGENT_NAME", "").strip()
    if team and agent:
        args = {**args, "_caller_team": team, "_caller_agent": agent}
    payload = {"op": op, "caller": caller, "args": args, "token": token}
    if idempotency_key:
        payload["idempotency_key"] = idempotency_key
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path()))
            sock.sendall((json.dumps(payload) + "\n").encode())
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
    except OSError as exc:
        return 2, {"ok": False, "error": f"cannot reach OBS control socket {socket_path()}: {exc}"}
    try:
        response = json.loads(b"".join(chunks).decode() or "{}")
    except ValueError:
        return 2, {"ok": False, "error": "malformed response from OBS"}
    if response.get("auth") is False:
        return 2, response
    return (0 if response.get("ok") else 1), response


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="obs-agentctl", description=__doc__.split("\n\n")[0])
    ap.add_argument("--as", dest="caller", default=None, help="who is calling (audit + sender label); required")
    ap.add_argument("--idempotency-key", default=None)
    ap.add_argument("--json", action="store_true", help="print the full JSON response")
    # The same global flags are accepted after the op too (ops-1.11.5). SUPPRESS keeps a
    # subcommand from overwriting a value given before the op with its own default.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--as", dest="caller", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--idempotency-key", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("ping", parents=[common])
    m = sub.add_parser("message", parents=[common], help="SendInboxMessage as external:NAME")
    m.add_argument("--team", dest="team_name", required=True)
    m.add_argument("--to", dest="recipient", required=True)
    m.add_argument("--text", dest="content", required=True)
    m.add_argument("--summary", default=None)
    m.add_argument("--allow-cold-wake", action="store_true")
    la = sub.add_parser("launch", parents=[common], help="AgentTask as if PARENT called it")
    la.add_argument("--parent-team", required=True)
    la.add_argument("--parent", dest="parent_agent", required=True)
    la.add_argument("--name", dest="display_name", required=True)
    la.add_argument("--prompt", default="")
    la.add_argument("--prompt-file", default="")
    mode = la.add_mutually_exclusive_group()
    mode.add_argument("--fork", dest="fork", action="store_true", default=True)
    mode.add_argument("--fresh", dest="fork", action="store_false")
    la.add_argument("--model", default=None)
    la.add_argument("--effort", default=None)
    la.add_argument("--hooks", default=None, help="JSON hook map, as for AgentTask")
    la.add_argument("--session-source", default=None)
    la.add_argument("--allow-cold-wake", action="store_true")
    la.add_argument("--no-notify-parent", dest="notify_parent_on_completion", action="store_false", default=None,
                    help="a successful finish does not wake the parent (failures and stops still do); obs-119")
    st = sub.add_parser("stop", parents=[common], help="stop an exact native child generation as PARENT; report cleanup separately")
    st.add_argument("--parent-team", required=True)
    st.add_argument("--parent", dest="parent_agent", required=True)
    st.add_argument("--team", dest="team_name", required=True)
    st.add_argument("--agent", dest="agent_name", required=True)
    st.add_argument("--expected-task-id", required=True)
    st.add_argument("--expected-launch-parent-message-id", required=True, type=int)
    st.add_argument("--observe-only", action="store_true", help="observe this generation's runtime/owned-tool cleanup without requesting a stop")
    reset = sub.add_parser("idle-reset", parents=[common], help="inspect or reset one over-budget idle route")
    reset.add_argument("--team", dest="team_name", required=True)
    reset.add_argument("--agent", dest="agent_name", required=True)
    reset.add_argument("--chat-id", type=int, required=True)
    reset.add_argument("--thread-id", type=int, required=True)
    reset.add_argument("--apply", action="store_true", help="apply after supplying the observed session and head")
    reset.add_argument("--expected-session")
    reset.add_argument("--expected-head")
    reset.add_argument("--expected-revision")
    nt = sub.add_parser(
        "new-tree", parents=[common],
        help="new root tree: a new topic in an EXISTING group chat whose first turn is PROMPT",
    )
    nt.add_argument("--title", required=True)
    nt.add_argument("--prompt", default="")
    nt.add_argument("--prompt-file", default="")
    nt.add_argument("--chat-id", type=int, default=None, help="existing forum chat id")
    nt.add_argument("--chat", default=None, help="chat id or chat-registry name (Agent Operations/chat-registry.json)")
    nt.add_argument("--model", default=None)
    nt.add_argument("--effort", default=None)
    nt.add_argument("--hooks", default=None, help="JSON hook map for the new root; default: new-chat hooks")
    nt.add_argument("--env", default=None, help="JSON env overrides for the new root")
    nt.add_argument("--origin-team", default=None, help="launching agent's root_team_key (report-back target)")
    nt.add_argument("--origin-agent", default=None, help="launching agent's agent_name (report-back target)")
    return ap


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    ns = parser.parse_args(argv)
    if not ns.caller:
        parser.error("--as NAME is required (before or after the op)")
    op = {"new-tree": "new_tree", "idle-reset": "idle_reset"}.get(ns.op, ns.op)
    skip = {"caller", "idempotency_key", "json", "op"}
    args = {k: v for k, v in vars(ns).items() if k not in skip and v not in (None, "")}
    code, response = send_request(op, ns.caller, args, idempotency_key=ns.idempotency_key)
    if ns.json:
        print(json.dumps(response, indent=1))
    else:
        print(response.get("text") or response.get("error") or json.dumps(response))
    return code


if __name__ == "__main__":
    sys.exit(main())
