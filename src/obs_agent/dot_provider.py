"""Dot provider over the deployed ``dot-web`` helper.

Dot is a chat-only singleton: one existing web thread, reached through the
helper's owned Firefox window. The helper is the single writer for that thread:
every step holds the one ChatGPT account mutex, and a detached send writes one
shared pending-turn marker that refuses any further send until that turn is
collected or its exact marker cleared. This provider sends a job at most once,
collects only its own pending turn, and treats anything it cannot prove as
``unknown`` rather than retrying. It never uses the Telegram event receiver.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

from obs_agent.external_agents import MANIFESTS, AgentBinding, AgentMessage, EventSink, ProviderEvent, ProviderResult

Runner = Callable[[list[str], str | None], Awaitable[int]]

DEFAULT_HELPER = Path("/workspace/runtime/bin/dot-web")
DEFAULT_PENDING = Path("/workspace/runtime/state/chatgpt-web/dot-pending.json")
COLLECT_PENDING = 76  # helper exit code: the turn has not finished yet
# Refusals before anything is typed that only mean "not now": another ChatGPT/Dot step holds the
# account mutex, or another writer's Dot turn is still open.
RETRYABLE_BEFORE_SEND = {"mutex-busy", "dot-turn-pending"}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64


def editor_text(text: str) -> str:
    """The text as Dot's composer holds it: no blank lines, no leading indentation.

    The helper refuses to send unless the composer reads back exactly the prompt
    (``prompt-readback-mismatch``), and Dot's editor drops blank lines and leading
    spaces, so a prompt with either is never sent (live, 2026-12-10).
    """
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


async def _run(command: list[str], input_text: str | None) -> int:
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await process.communicate(input_text.encode("utf-8") if input_text is not None else None)
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=90)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        raise
    return process.returncode


class DotProvider:
    def __init__(self, helper: Path = DEFAULT_HELPER, state_root: Path | None = None, *,
                 pending_file: Path = DEFAULT_PENDING, python: str | None = None,
                 runner: Runner = _run, collect_timeout: float = 30, owner: str | None = None):
        if state_root is None:
            raise ValueError("a private state root is required")
        self.helper = Path(helper)
        self.root = Path(state_root)
        self.pending_file = Path(pending_file)
        self.python = python
        self.runner = runner
        self.collect_timeout = collect_timeout
        self.owner = owner  # the mutex owner label; the calling agent's own name when it has one

    def _job(self, message: AgentMessage) -> Path:
        return self.root / _hash(message.message_id)

    def _command(self, binding: AgentBinding, receipt: Path, operation: str, *args: str, timeout: float = 90) -> list[str]:
        prefix = [self.python, str(self.helper)] if self.python else [str(self.helper)]
        return [*prefix, "--owner", self.owner or "obs-dot:" + binding.agent, "--timeout", str(timeout),
                "--stable-seconds", "5", "--receipt-file", str(receipt), "--pending-file", str(self.pending_file),
                operation, *args]

    async def capabilities(self, binding: AgentBinding) -> dict[str, str]:
        return dict(MANIFESTS["dot"].capabilities)

    async def create(self, config: dict[str, Any]) -> ProviderResult:
        return ProviderResult("unsupported", {"reason": "Dot is one existing identity"})

    async def attach(self, binding: AgentBinding) -> ProviderResult:
        return ProviderResult("completed", {"provider_health": "unknown"})

    async def resume(self, binding: AgentBinding) -> ProviderResult:
        return ProviderResult("completed", {"provider_health": "unknown"})

    async def send(self, binding: AgentBinding, message: AgentMessage, emit: EventSink) -> ProviderResult:
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        job = self._job(message)
        try:
            job.mkdir(mode=0o700)
        except FileExistsError:
            # An earlier process may already have clicked send for this job.
            return ProviderResult("unknown", {"reason": "existing-send-intent"})
        nonce = "OBS-DOT-" + _hash(message.message_id)[:32].upper()
        prompt = editor_text(message.content + "\nEnd your final answer with this exact correlation marker on its own line: " + nonce)
        _private_write(job / "intent.json", json.dumps({"message_id": message.message_id,
            "correlation_id": message.correlation_id, "prompt_sha256": _hash(prompt), "nonce": nonce}))
        receipt = job / "send.json"
        code = await self.runner(self._command(binding, receipt, "send", "--stdin", "--response-file",
            str(job / "response.txt"), "--nonce", nonce, "--detach"), prompt)
        result = self._receipt(receipt)
        if code != 0 or not result or result.get("result") != "sent-pending" or not result.get("send_called"):
            if result and result.get("send_called") is False:
                if result.get("error") in RETRYABLE_BEFORE_SEND:
                    # Nothing was typed: forget this attempt so the job can be sent later.
                    for leftover in job.glob("*"):
                        leftover.unlink()
                    job.rmdir()
                    return ProviderResult("busy", {"error": result["error"]})
                return ProviderResult("failed-before-send", {"error": result.get("error", "send-failed")})
            return ProviderResult("unknown", {"reason": "send-unconfirmed"})
        acceptance = result.get("send_acceptance", {})
        if not acceptance.get("accepted") or not _is_sha(acceptance.get("prompt_message_sha256")) or not result.get("cleanup", {}).get("complete"):
            return ProviderResult("unknown", {"reason": "send-or-cleanup-unconfirmed"})
        if not _is_sha(result.get("pending_turn", {}).get("sha256")):
            return ProviderResult("unknown", {"reason": "pending-marker-missing"})
        return ProviderResult("accepted", {"pending_sha256": result["pending_turn"]["sha256"]})

    def _completed(self, job: Path, result: dict | None, marker: str) -> ProviderResult | None:
        """The verified reply from a finished collect receipt, or None when the receipt is not one."""
        if not result or result.get("result") != "complete":
            return None
        # The turn is bound by our own pending marker (exact prompt, nonce, baseline) and the job's unique
        # nonce in the answer. Dot's message ids are not: the owner message's data-message-id seen at send
        # acceptance differs from the one at completion (live, 2026-12-10), so it is evidence only.
        completion = result.get("completion", {})
        # Window cleanup is the helper's hygiene, reported in its receipt; it does not make a verified
        # answer to this turn less ours.
        if (result.get("pending_turn", {}).get("sha256") != marker or not result.get("pending_cleared")
                or not completion.get("nonce_matched")):
            return ProviderResult("unknown", {"reason": "correlation-unconfirmed"})
        try:
            text = (job / "response.txt").read_text(encoding="utf-8")
        except OSError:
            return ProviderResult("unknown", {"reason": "response-missing"})
        if _hash(text) != result.get("response", {}).get("sha256"):
            return ProviderResult("unknown", {"reason": "response-hash-mismatch"})
        nonce = (self._receipt(job / "intent.json") or {}).get("nonce")
        reply = "\n".join(line for line in text.splitlines() if not nonce or line.strip() != nonce).strip()
        return ProviderResult("completed", {"text": reply or text, "response_sha256": result["response"]["sha256"],
                                            "owner_message_id_stable":
                                            completion.get("prompt_message_sha256") == self._owner(job)})

    async def collect(self, binding: AgentBinding, message: AgentMessage, emit: EventSink) -> ProviderResult:
        job = self._job(message)
        sent = self._receipt(job / "send.json") or {}
        marker = sent.get("pending_turn", {}).get("sha256")
        if not _is_sha(marker):
            return ProviderResult("unknown", {"reason": "send-receipt-missing"})
        # A collect that finished before a crash already cleared the shared marker; recover it, never re-collect.
        earlier_receipts = sorted(job.glob("collect-*.json"))
        for earlier in earlier_receipts:
            recovered = self._completed(job, self._receipt(earlier), marker)
            if recovered is not None:
                return recovered
        try:
            current = hashlib.sha256(self.pending_file.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ProviderResult("unknown", {"reason": "pending-marker-gone"})
        if current != marker:
            return ProviderResult("unknown", {"reason": "another-turn-pending"})
        receipt = job / ("collect-" + str(len(earlier_receipts)).zfill(4) + ".json")
        # The helper re-checks the marker under the account mutex (dot-web v2.37), so a turn swapped in
        # after the check above is refused untouched instead of being collected and cleared.
        code = await self.runner(self._command(binding, receipt, "collect", "--response-file", str(job / "response.txt"),
                                               "--expected-pending-sha256", marker, timeout=self.collect_timeout), None)
        result = self._receipt(receipt)
        if code == COLLECT_PENDING and result and result.get("result") == "pending":
            if result.get("pending_turn", {}).get("sha256") != marker:
                return ProviderResult("unknown", {"reason": "another-turn-pending"})
            progress_path = result.get("progress", {}).get("path")
            if isinstance(progress_path, str):
                path = Path(progress_path)
                if path.resolve().parent != job.resolve() or not path.name.startswith("response.txt.progress-"):
                    return ProviderResult("unknown", {"reason": "invalid-progress-path"})
                progress = self._receipt(path)
                intent = self._receipt(job / "intent.json")
                if (not progress or not intent or not progress.get("nonterminal")
                        or progress.get("prompt_sha256") != intent.get("prompt_sha256")
                        or progress.get("nonce") != intent.get("nonce")):
                    return ProviderResult("unknown", {"reason": "uncorrelated-progress"})
                for reply in progress.get("replies", []):
                    if not isinstance(reply, dict) or not isinstance(reply.get("message_sha256"), str) or not isinstance(reply.get("text"), str):
                        return ProviderResult("unknown", {"reason": "invalid-progress"})
                    event_id = "dot-progress-" + _hash(message.message_id + ":" + reply["message_sha256"] + ":" + _hash(reply["text"]))
                    await emit(ProviderEvent("progress", message.message_id, message.correlation_id,
                                             {"text": reply["text"]}, event_id))
            return ProviderResult("pending", {"progress_seen": bool(progress_path)})
        if result and result.get("result") == "complete":
            # The helper exits 1 when only its window cleanup failed; the answer it wrote is still ours to verify.
            return self._completed(job, result, marker) or ProviderResult("unknown", {"reason": "collection-unconfirmed"})
        if code != 0 and result and result.get("error") == "pending-sha256-mismatch":
            return ProviderResult("unknown", {"reason": "another-turn-pending"})
        if code != 0 and result and result.get("error") == "mutex-busy":
            return ProviderResult("pending", {"reason": "mutex-busy"})
        if code != 0:
            return ProviderResult("unknown", {"reason": "collection-unconfirmed", "error": (result or {}).get("error")})
        return self._completed(job, result, marker) or ProviderResult("unknown", {"reason": "collection-unconfirmed"})

    def _owner(self, job: Path) -> str | None:
        return ((self._receipt(job / "send.json") or {}).get("send_acceptance") or {}).get("prompt_message_sha256")

    async def interrupt(self, binding: AgentBinding, message_id: str) -> ProviderResult:
        return ProviderResult("unsupported", {"reason": "Dot UI stop is not yet verified"})

    async def invoke(self, binding: AgentBinding, operation: str, arguments: dict[str, Any], emit: EventSink) -> ProviderResult:
        return ProviderResult("unsupported", {"operation": operation})

    @staticmethod
    def _receipt(path: Path) -> dict[str, Any] | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None
