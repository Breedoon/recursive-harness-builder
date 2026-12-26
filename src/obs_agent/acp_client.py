"""Antigravity (Gemini 4) OBS sessions over the official Agent Client Protocol (ops-826.4).

One ``antigravity acp`` stdio process serves one OBS session. The Antigravity session id
is the OBS session id, so OBS's own route state carries it across idle disconnects and
restarts and ``session/load`` resumes the same conversation in a fresh process.

Tools are Antigravity's own (file read/write, shell). Reads inside the session workspace
run without asking; everything else (reads outside it, edits, commands) asks the client
first, and OBS answers from a fixed policy: refused when the recording-privacy guard
(R38) refuses the equivalent Claude tool call or when it touches the Antigravity login,
allowed otherwise.

Messages are read by one reader in wire order, so a ``session/update`` that arrives before
the ``session/prompt`` response always belongs to that turn. Updates that arrive while no
turn is open (the history replay of ``session/load``, or anything after a response) are
dropped and counted, never attributed to the next turn.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from claude_agent_sdk import AssistantMessage, SystemMessage, TextBlock

from obs_agent.agy_client import AGY_BINARY, CARBON_MODEL, NEON_MODEL, AgyError, AgyResultMessage, agy_home

logger = logging.getLogger(__name__)

ACP_MODELS = {"gemini-4-hydrogen", "gemini-helium", NEON_MODEL, CARBON_MODEL}
# OBS tools an Antigravity agent gets through its tool server (obs_agent.agy_mcp). Forks stay out:
# an Antigravity conversation cannot be forked.
ACP_OBS_TOOLS = ("SendInboxMessage", "ReadInbox", "search_team", "session_lineage", "AgentTask",
                 "AgentTaskOutput", "AgentTaskStop", "CronCreate", "CronList", "CronDelete")
_THOUGHT_LEVELS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh", "auto": "high"}
_PRIVACY_GUARD = "Projects/Personal Projects/Agentic/Agent Operations/scripts/ops/recording_privacy.py"
_RPC_TIMEOUT = 120.0
_TURN_SILENCE = 1800.0  # no message at all from Antigravity for this long ends the turn as stalled
_CANCEL_GRACE = 30.0
# The CLI runs with HOME set to its login home, so these reach the login however they are spelled.
_LOGIN_MARKERS = (".gemini", ".config/antigravity", "antigravity-oauth-token", "credential-user-scope",
                  "$HOME", "${HOME}", "~/", "~\"", "~'", " ~ ")


class AcpProcessGone(RuntimeError):
    """The Antigravity process is gone; OBS may reconnect and resume (unlike AgyError)."""


def is_acp_model(model: str) -> bool:
    from obs_agent.config import parse_context_suffix, resolve_model

    return parse_context_suffix(resolve_model(model))[0].lower() in ACP_MODELS


def thought_level(effort: str) -> str:
    level = _THOUGHT_LEVELS.get((effort or "auto").strip().lower())
    if level is None:
        raise AgyError(f"Gemini 4 has no thinking level for effort {effort!r}")
    return level


def workspace_for(agent_name: str | None) -> Path:
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in (agent_name or "default"))[:120] or "default"
    root = Path(os.environ.get("OBS_AGY_WORKSPACES") or Path.home() / ".obs-agy" / "workspaces")
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    return path


class PermissionPolicy:
    """OBS's answer to an Antigravity tool permission request.

    Each request is mapped to the Claude tool call it amounts to (Bash, Read, Grep, Write or the
    ``mcp__obs-agent__*`` tool) and run through the same PreToolUse hooks the vault's
    ``.claude/settings.json`` gives Claude agents for that tool (recording privacy, freeze,
    shared-checkout, locked-file, launch and limits guards). Hooks with the catch-all ``*`` matcher
    measure Claude sessions (reserve, checkpoint) and are not run. As in Claude Code, exit 2 or a
    ``deny`` decision refuses; any other outcome lets the call through.
    """

    def __init__(self, vault: Path, workspace: Path, identity: dict[str, str] | None = None):
        self.vault = Path(vault)
        self.workspace = Path(workspace)
        self.guard = self.vault / _PRIVACY_GUARD
        self.logins = (agy_home(), agy_home(NEON_MODEL))
        self.identity = identity or {}

    def decide(self, tool_call: dict[str, Any]) -> str | None:
        """Return a refusal reason, or None to allow."""
        text = json.dumps(tool_call, ensure_ascii=False)
        name = str(tool_call.get("name") or "")
        raw = tool_call.get("rawInput") or tool_call.get("args") or {}
        if _is_obs_tool(tool_call):
            tool = name[len("mcp_obs_"):] if name.startswith("mcp_obs_") else name
            return self._hooks(f"mcp__obs-agent__{tool}", raw if isinstance(raw, dict) else {}, str(self.workspace))
        if any(str(login) in text for login in self.logins) or any(marker in text for marker in _LOGIN_MARKERS) or text.rstrip('"').endswith("~"):
            return "the Antigravity login is off limits (paths through ~, $HOME, .gemini or .config/antigravity are refused)"
        kind = str(tool_call.get("kind") or "")
        paths = [str(loc.get("path")) for loc in tool_call.get("locations") or [] if loc.get("path")]
        if kind == "execute":
            command = str(raw.get("CommandLine") or raw.get("command") or "")
            cwd = str(raw.get("Cwd") or raw.get("cwd") or self.workspace)
            return self._hooks("Bash", {"command": command}, cwd) if command else "command not readable"
        if kind in ("read", "search"):
            searching = kind == "search" or any(w in name for w in ("grep", "search", "find", "list", "glob"))
            for path in paths or [str(raw.get("Path") or raw.get("path") or "")]:
                if not path:
                    return "read target not readable"
                if searching:
                    reason = self._hooks("Grep", {"pattern": ".", "path": path, "output_mode": "content"},
                                         str(self.workspace))
                else:
                    reason = self._hooks("Read", {"file_path": path}, str(self.workspace))
                if reason:
                    return reason
            return None
        # Edits, deletes, moves and anything else: every path it names is judged as a read (so
        # nothing personal is moved or copied into the workspace, where reads never ask) and as a write.
        for path in paths + _paths_in(raw):
            reason = (self._hooks("Read", {"file_path": path}, str(self.workspace))
                      or self._hooks("Write", {"file_path": path, "content": ""}, str(self.workspace)))
            if reason:
                return reason
        return None

    def _settings_hooks(self, tool: str) -> list[str]:
        """Hooks whose matcher fully matches ``tool``. Catch-all hooks measure Claude sessions and are
        skipped, except for AgentTask, where the Claude reserve decides whether a launch may start."""
        try:
            settings = json.loads((self.vault / ".claude" / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        import re

        commands = []
        for entry in (settings.get("hooks") or {}).get("PreToolUse") or []:
            matcher = str(entry.get("matcher") or "")
            if matcher in ("", "*"):
                if tool == "mcp__obs-agent__AgentTask":
                    commands += [h["command"] for h in entry.get("hooks") or []
                                 if h.get("type", "command") == "command" and h.get("command")]
                continue
            try:
                if not re.fullmatch(matcher, tool):
                    continue
            except re.error:
                continue
            commands += [h["command"] for h in entry.get("hooks") or [] if h.get("type", "command") == "command"
                         and h.get("command")]
        return commands

    def _hooks(self, tool: str, tool_input: dict[str, Any], cwd: str) -> str | None:
        commands = self._settings_hooks(tool)
        if tool in ("Bash", "Read", "Grep") and not self.guard.is_file():
            return "the recording-privacy guard is missing, so reads and commands outside the workspace are refused"
        if not commands and tool in ("Bash", "Read", "Grep"):
            commands = [f"python3 {_quote(str(self.guard))} hook"]
        payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                              "cwd": cwd, "session_id": self.identity.get("session_id") or "",
                              "transcript_path": ""})
        env = {**os.environ, "OPS_VAULT": str(self.vault), "CLAUDE_PROJECT_DIR": str(self.vault)}
        for key, name in (("team", "CLAUDE_CODE_TEAM_NAME"), ("agent", "CLAUDE_CODE_AGENT_NAME")):
            if self.identity.get(key):
                env[name] = self.identity[key]
        for command in commands:
            try:
                done = subprocess.run(["bash", "-c", command], input=payload, capture_output=True, text=True,
                                      timeout=60, env=env, cwd=str(self.vault))
            except (OSError, subprocess.TimeoutExpired):
                if tool in ("Bash", "Read", "Grep"):
                    return "a vault hook could not run, so this read or command is refused"
                continue
            if done.returncode == 2:
                return (done.stderr.strip().splitlines() or ["refused by a vault hook"])[0][:300]
            if done.returncode == 0 and done.stdout.strip().startswith("{"):
                try:
                    out = json.loads(done.stdout)
                except ValueError:
                    continue
                specific = out.get("hookSpecificOutput") or {}
                if specific.get("permissionDecision") == "deny" or out.get("decision") == "block":
                    return str(specific.get("permissionDecisionReason") or out.get("reason")
                               or "refused by a vault hook")[:300]
        return None


def _is_obs_tool(tool_call: dict[str, Any]) -> bool:
    """A call to one of OBS's own tools on the ``obs`` MCP server (its handler does the checking)."""
    name = str(tool_call.get("name") or "")
    return name.startswith("mcp_obs_") and name[len("mcp_obs_"):] in ACP_OBS_TOOLS


def _paths_in(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.startswith("/") else []
    if isinstance(value, dict):
        return [p for v in value.values() for p in _paths_in(v)]
    if isinstance(value, list):
        return [p for v in value for p in _paths_in(v)]
    return []


def _quote(path: str) -> str:
    return "'" + path.replace("'", "'\\''") + "'"


class AcpAgyClient:
    """An OBS session backed by one Antigravity ACP conversation (fresh or resumed)."""

    def __init__(self, model: str, effort: str, *, vault: Path, workspace: Path, env: dict[str, str],
                 resume_session_id: str | None = None, obs_tools: dict[str, str] | None = None):
        from obs_agent.config import parse_context_suffix, resolve_model

        self.model = parse_context_suffix(resolve_model(model))[0].lower()
        if self.model not in ACP_MODELS:
            raise AgyError(f"Gemini model {self.model!r} is not served over ACP")
        self.thought = thought_level(effort)
        self.vault = Path(vault)
        self.workspace = Path(workspace)
        self.policy = PermissionPolicy(self.vault, self.workspace, identity={
            "team": (obs_tools or {}).get("team", ""), "agent": (obs_tools or {}).get("agent", "")})
        self.env = {**os.environ, **env, "HOME": str(agy_home(self.model)), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "AGY_ADC_AUTH"):
            self.env.pop(name, None)
        self.resume_session_id = resume_session_id
        self.obs_tools = obs_tools
        self.session_id: str | None = None
        self.process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._seq = 0
        self._turn: asyncio.Queue | None = None
        self._turn_id: int | None = None
        self._current: asyncio.Queue | None = None
        self._denied: list[str] = []
        self._first_response = True
        self.dropped_updates = 0
        self._noted = False
        self._cancelled = False
        self._cancel_watch: asyncio.Task | None = None

    # -- wire ---------------------------------------------------------------
    async def _send(self, value: dict[str, Any]) -> None:
        if self.process is None or self.process.stdin is None or self.process.returncode is not None:
            raise AcpProcessGone("Antigravity session is not running")
        try:
            self.process.stdin.write((json.dumps(value) + "\n").encode())
            await self.process.stdin.drain()
        except (OSError, RuntimeError) as exc:
            raise AcpProcessGone("Antigravity input stream failed") from exc

    async def _request_start(self, method: str, params: dict[str, Any]) -> tuple[int, asyncio.Future]:
        self._seq += 1
        rid = self._seq
        future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid, future

    async def _request(self, method: str, params: dict[str, Any], timeout: float = _RPC_TIMEOUT) -> dict[str, Any]:
        rid, future = await self._request_start(method, params)
        try:
            response = await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(rid, None)
        if "error" in response:
            raise AgyError(f"Antigravity {method} failed: {response['error'].get('message', 'error')}")
        return response.get("result") or {}

    async def _read_loop(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    logger.warning("[acp] malformed line from Antigravity dropped")
                    continue
                method = message.get("method")
                if method is None:
                    future = self._pending.get(message.get("id"))
                    if future is not None and not future.done():
                        future.set_result(message)
                    if self._turn is not None and message.get("id") == self._turn_id:
                        self._turn.put_nowait(("end", message))
                        self._turn, self._turn_id = None, None
                elif method == "session/update":
                    if self._turn is not None:
                        self._turn.put_nowait(("update", (message.get("params") or {}).get("update") or {}))
                    else:
                        self.dropped_updates += 1
                elif method == "session/request_permission":
                    await self._answer_permission(message)
                elif "id" in message:
                    await self._send({"jsonrpc": "2.0", "id": message["id"],
                                      "error": {"code": -32601, "message": "not offered by OBS"}})
        except (AgyError, AcpProcessGone):
            logger.warning("[acp] reply to Antigravity failed; reader stopping")
        finally:
            closed = {"error": {"message": "Antigravity exited"}}
            for future in self._pending.values():
                if not future.done():
                    future.set_result(closed)
            if self._turn is not None:
                self._turn.put_nowait(("end", closed))
                self._turn, self._turn_id = None, None

    async def _answer_permission(self, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        tool_call = params.get("toolCall") or {}
        options = params.get("options") or []
        try:
            reason = await asyncio.to_thread(self.policy.decide, tool_call)
        except Exception:  # fail closed
            logger.exception("[acp] permission policy failed")
            reason = "the OBS permission check failed"
        want = "reject_once" if reason else "allow_once"
        option = next((o for o in options if o.get("kind") == want), None)
        if reason:
            title = str(tool_call.get("title") or tool_call.get("name") or "a tool call")[:120]
            self._denied.append(f"{title}: {reason}")
        outcome = ({"outcome": "selected", "optionId": option["optionId"]} if option else {"outcome": "cancelled"})
        logger.info("[acp] permission %s %s -> %s", tool_call.get("kind"), tool_call.get("name"),
                    "deny" if reason else "allow")
        await self._send({"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}})

    # -- session ------------------------------------------------------------
    async def connect(self) -> None:
        self.process = await asyncio.create_subprocess_exec(
            AGY_BINARY, "acp", "--stdio", "--disable-telemetry",
            cwd=str(self.workspace), env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        self._reader = asyncio.create_task(self._read_loop())
        try:
            init = await self._request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "obs", "version": "1"},
            })
            if init.get("protocolVersion") != 1:
                raise AgyError("Antigravity speaks a different ACP version")
            params = {"cwd": str(self.workspace), "mcpServers": self._mcp_servers()}
            if self.resume_session_id:
                session = await self._request("session/load", {**params, "sessionId": self.resume_session_id})
                session_id = self.resume_session_id
            else:
                session = await self._request("session/new", params)
                session_id = session.get("sessionId")
            if not session_id:
                raise AgyError("Antigravity returned no session id")
            self.session_id = session_id
            self.policy.identity["session_id"] = session_id
            await self._select("model", self.model, session)
            await self._select("thought_level", self.thought, session)
        except BaseException:
            await self.disconnect()
            raise

    def _mcp_servers(self) -> list[dict[str, Any]]:
        """The OBS tool server, when OBS gave this session an identity and token."""
        if not self.obs_tools:
            return []
        from obs_agent.control import daemon_control_dir

        directory = daemon_control_dir()
        if directory is None:
            return []
        source = str(Path(__file__).resolve().parents[1])
        env = {"OBS_AGY_TEAM": self.obs_tools["team"], "OBS_AGY_AGENT": self.obs_tools["agent"],
               "OBS_AGY_TOOL_TOKEN": self.obs_tools["token"], "PYTHONPATH": source,
               "OBS_CONTROL_DIR": str(directory)}
        return [{"name": "obs", "command": sys.executable, "args": ["-m", "obs_agent.agy_mcp"],
                 "env": [{"name": k, "value": v} for k, v in env.items()]}]

    async def _select(self, category: str, value: str, session: dict[str, Any]) -> None:
        options = [o for o in session.get("configOptions") or [] if o.get("category") == category]
        if len(options) != 1:
            raise AgyError(f"Antigravity offers no single {category} setting")
        if options[0].get("currentValue") == value:
            return
        changed = await self._request("session/set_config_option", {
            "sessionId": self.session_id, "configId": options[0]["id"], "value": value})
        if not any(o.get("id") == options[0]["id"] and o.get("currentValue") == value
                   for o in changed.get("configOptions") or []):
            raise AgyError(f"Antigravity did not confirm {category} {value}")

    async def query(self, prompt: str) -> None:
        if self.session_id is None:
            raise AgyError("Antigravity session is not connected")
        if self._turn is not None:
            # A previous turn is still open (e.g. a cancel not yet honoured): reconnecting and
            # resuming is the clean way on.
            raise AcpProcessGone("Antigravity is still finishing the previous turn")
        note = (f"OBS provider note: you are an OBS agent on a Gemini model through Antigravity, with your own file "
                f"and shell tools. Your workspace is {self.workspace}; the vault is {self.vault}. OBS answers "
                "tool permission prompts: reads of Daniel's recordings and anything derived from them are "
                "refused (R38), as is the Antigravity login. OBS's own tools (SendInboxMessage, ReadInbox, "
                "search_team, AgentTask and the rest) are on the MCP server named obs; use them to message "
                "or launch agents. Your final text reply is what OBS delivers to your topic.\n\n")
        # Said once per conversation: a resumed conversation already holds it.
        first = not self.resume_session_id and not self._noted
        self._noted = True
        await self.query_raw((note if first else "") + prompt)

    async def query_raw(self, text: str) -> None:
        self._denied = []
        self._cancelled = False
        self._seq += 1
        rid = self._seq
        future = asyncio.get_running_loop().create_future()
        future.add_done_callback(lambda _f, rid=rid: self._pending.pop(rid, None))
        self._pending[rid] = future
        self._current = self._turn = asyncio.Queue()
        self._turn_id = rid
        await self._send({"jsonrpc": "2.0", "id": rid, "method": "session/prompt", "params": {
            "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]}})

    async def receive_response(self):
        if self.session_id is None:
            raise AgyError("Antigravity session is not connected")
        if self._first_response:
            self._first_response = False
            yield SystemMessage(subtype="init", data={"session_id": self.session_id})
        turn, self._current = self._current, None
        if turn is None:
            raise AgyError("No Antigravity turn is open")
        chunks: list[str] = []
        refused: list[str] = []
        follow_ups = 0
        while True:
            try:
                kind, payload = await asyncio.wait_for(turn.get(), _TURN_SILENCE)
            except asyncio.TimeoutError:
                await self.disconnect()
                raise AcpProcessGone(f"Antigravity sent nothing for {_TURN_SILENCE:.0f}s; turn abandoned") from None
            if kind == "update":
                if payload.get("sessionUpdate") == "agent_message_chunk":
                    content = payload.get("content") or {}
                    if content.get("type") == "text":
                        chunks.append(content.get("text") or "")
                continue
            stop = (payload.get("result") or {}).get("stopReason")
            # Antigravity ends its turn when a permission is refused. Tell it why and let it
            # carry on without that action, within the same OBS turn (twice at most).
            if (self._denied and stop == "end_turn" and not payload.get("error") and follow_ups < 2
                    and not self._cancelled):
                follow_ups += 1
                chunks.append("\n\n")
                refused.extend(self._denied)
                notice = ("(OBS: these actions were refused and will stay refused: " + "; ".join(self._denied)
                          + ". Continue the task without them and give your answer.)")
                await self.query_raw(notice)
                turn, self._current = self._current, None
                continue
            break
        error = payload.get("error")
        result = payload.get("result") or {}
        stop = result.get("stopReason")
        text = "".join(chunks).strip()
        refused.extend(self._denied)
        if refused:
            text = (text + "\n\n" if text else "") + "OBS refused: " + "; ".join(dict.fromkeys(refused))
        failed = bool(error) or stop not in ("end_turn", "max_tokens", "max_turn_requests", "cancelled")
        if error:
            text = text or f"Antigravity request failed: {error.get('message', 'error')}"
        if text:
            yield AssistantMessage(content=[TextBlock(text=text)], model=self.model)
        usage = result.get("usage") or {}
        yield AgyResultMessage(
            subtype="error_during_execution" if failed else "success",
            duration_ms=0, duration_api_ms=0, is_error=failed, num_turns=1,
            session_id=self.session_id,
            usage={"input_tokens": usage.get("inputTokens"), "output_tokens": usage.get("outputTokens"),
                   "cache_read_input_tokens": usage.get("cachedReadTokens")},
            result=text,
        )

    async def interrupt(self) -> None:
        """Ask Antigravity to cancel; if the turn has not ended within the grace, stop the process."""
        if self.session_id is not None and self._turn is not None:
            self._cancelled = True
            try:
                await self._send({"jsonrpc": "2.0", "method": "session/cancel",
                                  "params": {"sessionId": self.session_id}})
            except AcpProcessGone:
                await self.disconnect()
                return
            if self._cancel_watch is None or self._cancel_watch.done():
                self._cancel_watch = asyncio.create_task(self._escalate_cancel(self._turn))
            return
        await self.disconnect()

    async def _escalate_cancel(self, turn: asyncio.Queue | None) -> None:
        await asyncio.sleep(_CANCEL_GRACE)
        if turn is not None and self._turn is turn:
            logger.warning("[acp] cancel not honoured in %.0fs; stopping Antigravity", _CANCEL_GRACE)
            await self.disconnect()

    async def disconnect(self) -> None:
        process, self.process = self.process, None
        if process is not None and process.returncode is None:
            if process.stdin is not None:
                with contextlib.suppress(Exception):
                    process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        if self._reader is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._reader, timeout=5)
            self._reader = None
