#!/usr/bin/env python3
"""Deterministic authenticated ChatGPT-web delegation helper.

The helper emits a secret-free JSON receipt on stdout. Prompt and response text
never appear in the receipt: prompts enter only through a file or stdin, and a
completed response is written to an explicit response file.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


SCHEMA = "obs.chatgpt-web.receipt.v1"
PENDING_SCHEMA = "obs.chatgpt-web.pending-turn.v1"
DETACH_ACCEPT_TIMEOUT = 90.0
LEASE_SCHEMA = "obs.chatgpt-web.external-lease.v1"
LOCK_PATH = Path("/workspace/runtime/locks/chatgpt-web-account.lock")
CHATGPT_ORIGIN = "https://chatgpt.com"
DEFAULT_TIMEOUT = 300.0
DEFAULT_STABLE_SECONDS = 2.0
# Post-window-open page-readiness wait cap. Raised 45 -> 120 in v2.3: two
# preflight failures (2026-09-18 09:06Z and 18:08Z) both consumed the 45s cap
# with last_path=sha256("None") while a fresh window demonstrably reached full
# load within 51s wall-clock. See CHANGELOG v2.3.
WINDOW_READY_TIMEOUT_CAP = 120.0
# A fresh window is narrow, so the sidebar (home of the profile control) starts collapsed. The opener is tried a few
# times, spaced out, because a click before the page has hydrated does nothing. It is clicked only while a visible
# "Show sidebar" control exists, so an open sidebar is never toggled shut. See CHANGELOG v2.28.
SIDEBAR_OPEN_ATTEMPTS = 5
SIDEBAR_OPEN_RETRY_SECONDS = 2.0
ID_RE =re.compile(r"^[A-Za-z0-9_-]{8,160}$")
PROJECT_ROUTE_RE = re.compile(r"^(g-p-[a-f0-9]{32})(?:-([a-z0-9]+(?:-[a-z0-9]+)*))?$")
RESPONSE_FILE_MODE = 0o600
OWNED_DRAFT_LENGTH = 530
OWNED_DRAFT_SHA256 = "8fcb0cbab7525186efd04b3a3f98c26040e39d6803e2f8bdfd5783c4ed8ee7c8"
OWNED_DRAFT_RECEIPT_SHA256 = "4d01adb8b38e76f583328332e27b0ee57be43623d1633e86969a0a90afb5e375"


class HelperError(RuntimeError):
    def __init__(self, code: str, **evidence: Any) -> None:
        super().__init__(code)
        self.code = code
        self.evidence = evidence


class Interrupted(HelperError):
    def __init__(self, signum: int) -> None:
        super().__init__("interrupted", signal=signum)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_visible(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).split())


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_or_none(value: str | None) -> str | None:
    return sha256_text(value) if value else None


def external_lease_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        key: record[key]
        for key in (
            "schema",
            "owner",
            "route",
            "operation",
            "nonce",
            "issued_at_epoch",
            "expires_at_epoch",
            "ubuntu_mutex_owner_token_sha256",
        )
    }


def sign_external_lease(
    owner_token: str,
    owner: str,
    operation: str,
    *,
    nonce: str | None = None,
    issued_at_epoch: int | None = None,
    lifetime_seconds: int = 900,
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{64}", owner_token):
        raise HelperError("external-mutex-signing-key-invalid")
    issued = int(time.time()) if issued_at_epoch is None else int(issued_at_epoch)
    lease_nonce = nonce or hashlib.sha256(uuid.uuid4().bytes).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", lease_nonce):
        raise HelperError("external-mutex-lease-invalid")
    payload = {
        "schema": LEASE_SCHEMA,
        "owner": owner,
        "route": "mac",
        "operation": operation,
        "nonce": lease_nonce,
        "issued_at_epoch": issued,
        "expires_at_epoch": issued + int(lifetime_seconds),
        "ubuntu_mutex_owner_token_sha256": sha256_text(owner_token),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(bytes.fromhex(owner_token), canonical, hashlib.sha256).hexdigest()
    return {
        **payload,
        "verification_key": owner_token,
        "signature": signature,
    }


def verify_external_lease(
    record: dict[str, Any],
    *,
    expected_owner: str,
    expected_operation: str,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    try:
        payload = external_lease_payload(record)
        key = str(record["verification_key"])
        signature = str(record["signature"])
    except (KeyError, TypeError) as exc:
        raise HelperError("external-mutex-lease-invalid") from exc
    if payload["schema"] != LEASE_SCHEMA or payload["route"] != "mac":
        raise HelperError("external-mutex-lease-invalid")
    if payload["owner"] != expected_owner or payload["operation"] != expected_operation:
        raise HelperError("external-mutex-lease-binding-mismatch")
    if not re.fullmatch(r"[0-9a-f]{64}", str(payload["nonce"])):
        raise HelperError("external-mutex-lease-invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", key) or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise HelperError("external-mutex-lease-invalid")
    if payload["ubuntu_mutex_owner_token_sha256"] != sha256_text(key):
        raise HelperError("external-mutex-lease-signature-invalid")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    expected_signature = hmac.new(bytes.fromhex(key), canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_signature):
        raise HelperError("external-mutex-lease-signature-invalid")
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    if now < int(payload["issued_at_epoch"]) - 60 or now > int(payload["expires_at_epoch"]):
        raise HelperError("external-mutex-lease-expired")
    return {
        "lease_nonce_sha256": sha256_text(str(payload["nonce"])),
        "lease_signature_sha256": sha256_text(signature),
        "ubuntu_mutex_owner_token_sha256": str(payload["ubuntu_mutex_owner_token_sha256"]),
        "issued_at_epoch": int(payload["issued_at_epoch"]),
        "expires_at_epoch": int(payload["expires_at_epoch"]),
    }


def sanitize_previous_mutex_state(value: Any) -> Any:
    raw_key_fields = {"owner_token", "verification_key", "hmac_key", "lease_key", "external_lease_key"}
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, child in value.items():
            if key in raw_key_fields and isinstance(child, str):
                sanitized[f"{key}_sha256"] = sha256_text(child)
            else:
                sanitized[key] = sanitize_previous_mutex_state(child)
        return sanitized
    if isinstance(value, list):
        return [sanitize_previous_mutex_state(child) for child in value]
    return value


def validate_owned_draft_proof(record: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schema": "obs.chatgpt-web.owned-draft-proof.v1",
        "draft_length": OWNED_DRAFT_LENGTH,
        "draft_sha256": OWNED_DRAFT_SHA256,
        "prior_receipt_sha256": OWNED_DRAFT_RECEIPT_SHA256,
        "prior_operation": "new",
        "prior_terminal_state": "prompt-readback-mismatch",
        "message_sent": False,
        "helper_owned": True,
    }
    chronology = record.get("chronology")
    if (
        any(record.get(key) != expected for key, expected in required.items())
        or record.get("raw_draft_retained") is not False
        or not isinstance(chronology, dict)
        or chronology.get("prior_cleanup_complete") is not True
        or chronology.get("prior_nonce_consumed") is not False
        or chronology.get("prior_response_or_handoff_created") is not False
        or not isinstance(chronology.get("prior_window_id"), int)
    ):
        raise HelperError("owned-draft-proof-invalid")
    return {
        "proof_sha256": sha256_text(json.dumps(record, sort_keys=True, separators=(",", ":"))),
        "draft_length": OWNED_DRAFT_LENGTH,
        "draft_sha256": OWNED_DRAFT_SHA256,
        "prior_receipt_sha256": OWNED_DRAFT_RECEIPT_SHA256,
    }


def native_unicode_chunks(text: str, size: int = 20) -> list[str]:
    if size <= 0:
        raise ValueError("size must be positive")
    return [text[index : index + size] for index in range(0, len(text), size)]


def utf16_code_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def mismatch_category(expected: str | None, observed: str | None) -> str:
    if expected is None:
        return "insertion"
    if observed is None:
        return "deletion"
    line_separators = {"\n", "\r", "\u0085", "\u2028", "\u2029"}
    if expected in line_separators or observed in line_separators:
        return "line-boundary"
    if expected.isspace() or observed.isspace():
        return "whitespace"
    if unicodedata.normalize("NFC", expected) == unicodedata.normalize("NFC", observed):
        return "unicode-normalization"
    return f"unicode-category-{unicodedata.category(expected)}-to-{unicodedata.category(observed)}"


def text_diagnostic(expected: str, observed: str) -> tuple[dict[str, Any], dict[str, Any]]:
    mismatches: list[dict[str, Any]] = []
    for index in range(max(len(expected), len(observed))):
        expected_char = expected[index] if index < len(expected) else None
        observed_char = observed[index] if index < len(observed) else None
        if expected_char == observed_char:
            continue
        category = mismatch_category(expected_char, observed_char)
        mismatches.append(
            {
                "index": index,
                "category": category,
                "expected_codepoint": ord(expected_char) if expected_char is not None else None,
                "observed_codepoint": ord(observed_char) if observed_char is not None else None,
                "expected_unicode_category": unicodedata.category(expected_char) if expected_char is not None else None,
                "observed_unicode_category": unicodedata.category(observed_char) if observed_char is not None else None,
            }
        )
    expected_boundaries = [index for index, char in enumerate(expected) if char in {"\n", "\r", "\u0085", "\u2028", "\u2029"}]
    observed_boundaries = [index for index, char in enumerate(observed) if char in {"\n", "\r", "\u0085", "\u2028", "\u2029"}]
    private = {
        "schema": "obs.chatgpt-web.private-text-diagnostic.v1",
        "expected_length": len(expected),
        "expected_sha256": sha256_text(expected),
        "observed_length": len(observed),
        "observed_sha256": sha256_text(observed),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "expected_line_boundary_positions": expected_boundaries,
        "observed_line_boundary_positions": observed_boundaries,
        "raw_text_retained": False,
    }
    projection = {
        "expected_length": len(expected),
        "expected_sha256": sha256_text(expected),
        "observed_length": len(observed),
        "observed_sha256": sha256_text(observed),
        "mismatch_count": len(mismatches),
        "first_mismatch_index": mismatches[0]["index"] if mismatches else None,
        "first_mismatch_category": mismatches[0]["category"] if mismatches else None,
        "line_boundary_mismatch_count": sum(item["category"] == "line-boundary" for item in mismatches),
        "expected_line_boundary_count": len(expected_boundaries),
        "observed_line_boundary_count": len(observed_boundaries),
        "exact_match": not mismatches,
        "raw_text_retained": False,
    }
    return private, projection


def vault_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == ".claude":
            return parent.parent
    raise HelperError("skill-layout-invalid")


def default_pin_path() -> Path:
    return Path(__file__).resolve().parents[1] / "profile-pin.json"


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HelperError("config-missing", path=str(path)) from exc
    except json.JSONDecodeError as exc:
        raise HelperError("config-invalid", path=str(path), line=exc.lineno) from exc
    if not isinstance(value, dict):
        raise HelperError("config-invalid", path=str(path), reason="object-required")
    return value


def load_owned_draft_proof(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    proof = load_json(Path(path))
    chronology = proof.get("chronology")
    valid = (
        proof.get("schema") == "obs.chatgpt-web.owned-draft-proof.v1"
        and isinstance(proof.get("draft_length"), int)
        and proof["draft_length"] > 0
        and isinstance(proof.get("draft_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", proof["draft_sha256"])
        and isinstance(proof.get("prior_receipt_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", proof["prior_receipt_sha256"])
        and proof.get("prior_operation") == "new"
        and proof.get("prior_terminal_state") == "prompt-readback-mismatch"
        and proof.get("message_sent") is False
        and proof.get("helper_owned") is True
        and proof.get("raw_draft_retained") is False
        and isinstance(chronology, dict)
        and chronology.get("prior_cleanup_complete") is True
        and chronology.get("prior_nonce_consumed") is False
        and chronology.get("prior_response_or_handoff_created") is False
    )
    if not valid:
        raise HelperError("owned-draft-proof-invalid")
    return {
        "draft_length": int(proof["draft_length"]),
        "draft_sha256": str(proof["draft_sha256"]),
        "prior_receipt_sha256": str(proof["prior_receipt_sha256"]),
        "prior_window_id": chronology.get("prior_window_id"),
        "helper_owned": True,
    }


def read_prompt(prompt_file: str | None, use_stdin: bool) -> str:
    if bool(prompt_file) == bool(use_stdin):
        raise HelperError("prompt-source-invalid", reason="choose-exactly-one-of-prompt-file-or-stdin")
    if use_stdin:
        prompt = sys.stdin.read()
    else:
        try:
            prompt = Path(str(prompt_file)).read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise HelperError("prompt-file-missing") from exc
    if prompt.endswith("\n"):
        prompt = prompt[:-1]
        if prompt.endswith("\r"):
            prompt = prompt[:-1]
    if not prompt:
        raise HelperError("prompt-empty")
    return prompt


def read_conversation_url(args: argparse.Namespace) -> str:
    inline = getattr(args, "conversation_url", None)
    url_file = getattr(args, "conversation_url_file", None)
    if bool(inline) == bool(url_file):
        raise HelperError(
            "conversation-source-invalid",
            reason="choose-exactly-one-of-conversation-url-or-conversation-url-file",
        )
    if url_file:
        try:
            value = Path(url_file).read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise HelperError("conversation-url-file-missing") from exc
    else:
        value = inline.strip()
    if not value:
        raise HelperError("conversation-url-empty")
    return value


def parse_chatgpt_url(url: str, allowed_shapes: set[str]) -> dict[str, Any]:
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != CHATGPT_ORIGIN:
        raise HelperError("stale-url", reason="wrong-origin")
    segments = [segment for segment in parts.path.split("/") if segment]
    shape = "unknown"
    project_id = None
    project_route_segment = None
    project_name_slug = None
    conversation_id = None
    if not segments:
        shape = "root"
    elif len(segments) == 2 and segments[0] == "c" and ID_RE.fullmatch(segments[1]):
        shape = "conversation"
        conversation_id = segments[1]
    elif len(segments) == 3 and segments[0] == "g" and segments[2] == "project":
        match = PROJECT_ROUTE_RE.fullmatch(segments[1])
        if match and match.group(2) is None:
            shape = "project-root"
            project_id = match.group(1)
            project_route_segment = segments[1]
    elif len(segments) == 4 and segments[0] == "g" and segments[2] == "c" and ID_RE.fullmatch(segments[3]):
        match = PROJECT_ROUTE_RE.fullmatch(segments[1])
        if match:
            shape = "project-conversation"
            project_id = match.group(1)
            project_route_segment = segments[1]
            project_name_slug = match.group(2)
            conversation_id = segments[3]
    if shape not in allowed_shapes:
        raise HelperError("stale-url", reason="unexpected-shape", observed_shape=shape)
    return {
        "origin": CHATGPT_ORIGIN,
        "shape": shape,
        "project_id": project_id,
        "project_route_segment": project_route_segment,
        "project_name_slug": project_name_slug,
        "conversation_id": conversation_id,
    }


def normalized_project_slug(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).lower()
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def add_run_marker(url: str, token: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["obs_chatgpt_run"] = token
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def sanitize_url(parsed: dict[str, Any]) -> dict[str, Any]:
    return {
        "origin": parsed["origin"],
        "shape": parsed["shape"],
        "project_id_sha256": hash_or_none(parsed.get("project_id")),
        "project_route_sha256": hash_or_none(parsed.get("project_route_segment")),
        "conversation_id_sha256": hash_or_none(parsed.get("conversation_id")),
    }


def message_receipt(node: dict[str, Any], nonce: str | None = None) -> dict[str, Any]:
    text = str(node.get("text") or "")
    message_id = str(node.get("id") or "")
    return {
        "order": int(node.get("order", 0)),
        "id_sha256": hash_or_none(message_id),
        "role": node.get("role"),
        "model_slug": node.get("model_slug"),
        "model_claim_scope": "rendered-ui-evidence-only" if node.get("model_slug") else None,
        "turn": node.get("turn"),
        "text_length": len(text),
        "text_sha256": sha256_text(text),
        "nonce_present": nonce in text if nonce else None,
    }


def canonical_assistant_answer(nodes: list[dict[str, Any]], prompt_sha256: str) -> tuple[str, list[dict[str, Any]]]:
    prompt_index = None
    for index, node in enumerate(nodes):
        if node.get("role") == "user" and sha256_text(str(node.get("text") or "")) == prompt_sha256:
            prompt_index = index
    if prompt_index is None:
        raise HelperError("prompt-node-not-found")

    after_prompt = nodes[prompt_index + 1 :]
    assistant_nodes = [node for node in after_prompt if node.get("role") == "assistant"]
    if not assistant_nodes:
        raise HelperError("assistant-response-missing")

    last = assistant_nodes[-1]
    last_turn = last.get("turn")
    if last_turn:
        selected = [node for node in assistant_nodes if node.get("turn") == last_turn]
    else:
        selected = []
        for node in reversed(after_prompt):
            if node.get("role") == "user":
                break
            if node.get("role") == "assistant":
                selected.append(node)
        selected.reverse()

    pieces: list[str] = []
    for node in selected:
        text = str(node.get("text") or "").strip()
        if not text:
            continue
        if any(text == existing or text in existing for existing in pieces):
            continue
        containing = [idx for idx, existing in enumerate(pieces) if existing in text]
        if containing:
            first = containing[0]
            pieces = [existing for idx, existing in enumerate(pieces) if idx not in containing]
            pieces.insert(first, text)
        else:
            pieces.append(text)
    answer = "\n\n".join(pieces).strip()
    if not answer:
        raise HelperError("assistant-response-empty")
    return answer, selected


def snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
    compact = [
        {
            "id": node.get("id"),
            "role": node.get("role"),
            "model_slug": node.get("model_slug"),
            "turn": node.get("turn"),
            "text_sha256": sha256_text(str(node.get("text") or "")),
        }
        for node in snapshot.get("messages", [])
    ]
    return sha256_text(json.dumps(compact, sort_keys=True, separators=(",", ":")))


@dataclass
class CompletionTracker:
    stable_seconds: float
    candidate_fingerprint: str | None = None
    candidate_at: float | None = None

    def observe(self, snapshot: dict[str, Any], now: float) -> bool:
        if snapshot.get("stop_present"):
            self.candidate_fingerprint = None
            self.candidate_at = None
            return False
        fingerprint = snapshot_fingerprint(snapshot)
        if self.candidate_fingerprint != fingerprint:
            self.candidate_fingerprint = fingerprint
            self.candidate_at = now
            return False
        return self.candidate_at is not None and now - self.candidate_at >= self.stable_seconds


@dataclass
class RenderedCompletionTracker:
    prompt: str
    baseline_text: str
    stable_seconds: float
    conversation_id: str | None = None
    candidate: str | None = None
    candidate_at: float | None = None
    # A detached collect (vault-y0j4) has no live baseline page: it carries the
    # echo count observed at send time instead of the baseline text.
    baseline_count: int | None = None

    def echo_pattern(self) -> str | None:
        prompt_pattern = r"\s+".join(re.escape(token) for token in self.prompt.split())
        return (r"(?m)^You said:\s*\n" + prompt_pattern + r"(?=\s|$)") if prompt_pattern else None

    def baseline_echoes(self) -> int:
        if self.baseline_count is not None:
            return self.baseline_count
        pattern = self.echo_pattern()
        return len(list(re.finditer(pattern, self.baseline_text))) if pattern else 0

    def own_echo_present(self, text: str) -> bool:
        pattern = self.echo_pattern()
        return bool(pattern) and len(list(re.finditer(pattern, text))) == self.baseline_echoes() + 1

    def observe(self, snapshot: dict[str, Any], now: float) -> str | None:
        parts = urlsplit(snapshot["href"])
        if f"{parts.scheme}://{parts.netloc}" != CHATGPT_ORIGIN:
            raise HelperError("stale-url", reason="wrong-origin")
        if re.fullmatch(r"/c/local-chatgpt(?:%3[aA]|:)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", parts.path):
            self.candidate = self.candidate_at = None
            return None
        parsed = parse_chatgpt_url(snapshot["href"], {"root", "project-root", "conversation", "project-conversation"})
        current_id = parsed["conversation_id"]
        if self.conversation_id and current_id != self.conversation_id:
            raise HelperError("stale-url", reason="wrong-conversation-during-response")
        if snapshot.get("stop_present") or snapshot.get("tool_confirmation_labels") or snapshot.get("tool_busy"):
            self.candidate = self.candidate_at = None
            return None
        text = str(snapshot.get("body_text") or "")
        prompt_pattern = r"\s+".join(re.escape(token) for token in self.prompt.split())
        echo_pattern = r"(?m)^You said:\s*\n" + prompt_pattern + r"(?=\s|$)"
        echoes = list(re.finditer(echo_pattern, text)) if prompt_pattern else []
        baseline_count = self.baseline_echoes()
        if len(echoes) != baseline_count + 1 or not current_id:
            self.candidate = self.candidate_at = None
            return None
        remainder = text[echoes[-1].end():]
        assistant = re.search(r"(?m)^ChatGPT said:\s*$", remainder)
        if not assistant:
            self.candidate = self.candidate_at = None
            return None
        answer = remainder[assistant.end():].strip()
        answer = re.sub(
            r"(?:^|\n)ChatGPT can make mistakes\. Check important info\.\s*\nLatest response(?:\s*\n(?:Pro|Extra High|Response complete))*\s*$",
            "", answer,
        ).strip()
        if not answer:
            self.candidate = self.candidate_at = None
            return None
        self.conversation_id = current_id
        candidate = sha256_text(f"{current_id}:{len(echoes)}:{answer}")
        if self.candidate != candidate:
            self.candidate, self.candidate_at = candidate, now
            return None
        if self.candidate_at is not None and now - self.candidate_at >= self.stable_seconds:
            return answer
        return None


class MissionMutex:
    def __init__(self, owner: str, route: str) -> None:
        self.owner = owner
        self.route = route
        self.handle: Any = None
        self.acquired_at: str | None = None
        self.released_at: str | None = None
        self.owner_token = sha256_text(f"{owner}:{os.getpid()}:{uuid.uuid4().hex}")
        self.previous: dict[str, Any] | None = None

    def acquire(self) -> None:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.handle = LOCK_PATH.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            self.handle = None
            raise HelperError("mutex-busy", lock_path=str(LOCK_PATH)) from exc
        self.handle.seek(0)
        raw = self.handle.read().strip()
        if raw:
            try:
                value = json.loads(raw)
                self.previous = sanitize_previous_mutex_state(value) if isinstance(value, dict) else None
            except json.JSONDecodeError:
                self.previous = {"state": "unreadable"}
        self.acquired_at = utc_now()
        self.write_state("acquired")

    def write_state(self, state: str, **extra: Any) -> None:
        if self.handle is None:
            return
        value = {
            "schema": "obs.chatgpt-web.mutex.v1",
            "state": state,
            "owner": self.owner,
            "owner_token_sha256": sha256_text(self.owner_token),
            "route": self.route,
            "acquired_at": self.acquired_at,
            **extra,
        }
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(json.dumps(value, sort_keys=True))
        self.handle.flush()
        os.fsync(self.handle.fileno())

    def release(self, cleanup: dict[str, Any]) -> None:
        if self.handle is None:
            return
        self.released_at = utc_now()
        state = "released" if cleanup.get("complete") else "cleanup-failed"
        self.write_state(state, released_at=self.released_at, cleanup=cleanup)
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()
        self.handle = None

    def receipt(self) -> dict[str, Any]:
        return {
            "path": str(LOCK_PATH),
            "mode": "local-owner",
            "owner": self.owner,
            "owner_token_sha256": sha256_text(self.owner_token),
            "acquired_at": self.acquired_at,
            "released_at": self.released_at,
        }


class ExternalMutexLease:
    """Mac-side receipt facade for the sole lock held by the Ubuntu broker."""

    def __init__(
        self,
        owner: str,
        route: str,
        operation: str,
        lease_file: str | None,
        previous_state_file: str | None,
    ) -> None:
        self.owner = owner
        self.route = route
        self.operation = operation
        self.lease_file = lease_file
        self.previous_state_file = previous_state_file
        self.handle: object | None = None
        self.acquired_at: str | None = None
        self.released_at: str | None = None
        self.previous: dict[str, Any] | None = None
        self.state = "not-acquired"
        self.verified_lease: dict[str, Any] | None = None

    def acquire(self) -> None:
        if self.route != "mac" or sys.platform != "darwin":
            raise HelperError("external-mutex-route-invalid")
        if not self.lease_file:
            raise HelperError("external-mutex-lease-invalid")
        record = load_json(Path(self.lease_file))
        self.verified_lease = verify_external_lease(
            record,
            expected_owner=self.owner,
            expected_operation=self.operation,
        )
        if self.previous_state_file:
            self.previous = load_json(Path(self.previous_state_file))
        self.handle = object()
        self.acquired_at = utc_now()
        self.state = "external-lease-active"

    def write_state(self, state: str, **extra: Any) -> None:
        self.state = state

    def release(self, cleanup: dict[str, Any]) -> None:
        if self.handle is None:
            return
        self.released_at = utc_now()
        self.state = "external-lease-released" if cleanup.get("complete") else "external-cleanup-failed"
        self.handle = None

    def receipt(self) -> dict[str, Any]:
        return {
            "path": str(LOCK_PATH),
            "mode": "external-ubuntu-held",
            "owner": self.owner,
            **(self.verified_lease or {}),
            "acquired_at": self.acquired_at,
            "released_at": self.released_at,
            "state": self.state,
        }


class Browser:
    def __init__(self, route: str) -> None:
        self.route = route
        self.mod = self._load_browser_module(route)
        try:
            self.client, self.root = self.mod.connect()
        except SystemExit as exc:
            raise HelperError("route-unavailable", route=route) from exc
        self.run_token = f"obs-chatgpt-{uuid.uuid4().hex}"
        self.window_id: int | None = None
        self.owned_context_id: str | None = None
        self.owned_tab_panel: str | None = None
        self.start_session_sha256 = self.browser_session_sha256()
        self.baseline_window_ids = self.window_ids()

    @staticmethod
    def _load_browser_module(route: str) -> Any:
        if route == "ubuntu-primary":
            os.environ["BROWSER_USE_RDP_HOST"] = "obs-browser"
            os.environ["BROWSER_USE_RDP_PORT"] = "6081"
            os.environ["BROWSER_USE_PRIMARY_ROUTE"] = "1"
            module_path = Path("/workspace/runtime/browser-use/bin/browser_use.py")
        elif route == "mac":
            if sys.platform != "darwin":
                raise HelperError(
                    "explicit-mac-fallback-required",
                    reason="run-this-helper-on-the-mac-through-mac-ssh",
                )
            module_path = vault_root() / ".claude/skills/browser-use/scripts/browser_use.py"
        else:
            raise HelperError("route-invalid")
        if not module_path.exists():
            raise HelperError("browser-use-module-missing", route=route)
        spec = importlib.util.spec_from_file_location(f"chatgpt_web_browser_{uuid.uuid4().hex}", module_path)
        if spec is None or spec.loader is None:
            raise HelperError("browser-use-module-invalid", route=route)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except (ImportError, ModuleNotFoundError) as exc:
            raise HelperError("browser-use-dependency-missing", route=route) from exc
        return module

    def disconnect(self) -> None:
        try:
            self.client.disconnect()
        except Exception:
            pass

    def eval_chrome(self, js: str, timeout: float = 20.0) -> Any:
        try:
            raw = self.mod.eval_chrome_js(self.client, self.root, js, timeout=timeout)
        except SystemExit as exc:
            raise HelperError("firefox-rdp-failure") from exc
        return json.loads(raw) if isinstance(raw, str) and raw[:1] in "[{" else raw

    def browser_session_sha256(self) -> str:
        value = self.eval_chrome(
            "JSON.stringify({pid: Services.appinfo.processID, started: String(Services.startup.getStartupInfo().process)})"
        )
        if not isinstance(value, dict):
            raise HelperError("firefox-session-unreadable")
        return sha256_text(json.dumps(value, sort_keys=True))

    def assert_session_unchanged(self) -> None:
        current = self.browser_session_sha256()
        if current != self.start_session_sha256:
            raise HelperError("firefox-restarted", previous=self.start_session_sha256, current=current)

    def window_ids(self) -> list[int]:
        value = self.eval_chrome(
            "JSON.stringify(Array.from(Services.wm.getEnumerator('navigator:browser')).map(w => w.docShell && w.docShell.outerWindowID).filter(Number.isSafeInteger))"
        )
        return [int(item) for item in value] if isinstance(value, list) else []

    def recover_previous_cleanup(self, previous: dict[str, Any] | None) -> dict[str, Any] | None:
        if not previous or previous.get("state") not in {"active", "cleanup-failed"}:
            return None
        if previous.get("route") and previous.get("route") != self.route:
            raise HelperError(
                "cleanup-recovery-route-mismatch",
                previous_route=previous.get("route"),
                selected_route=self.route,
            )
        cleanup = previous.get("cleanup") if isinstance(previous.get("cleanup"), dict) else previous
        old_window = cleanup.get("window_id")
        old_session = cleanup.get("browser_session_sha256")
        current_session = self.browser_session_sha256()
        if old_session and old_session != current_session:
            return {"state": "recovered-after-firefox-restart", "window_id": old_window}
        if not isinstance(old_window, int):
            raise HelperError("cleanup-recovery-unreadable")
        ids = self.window_ids()
        if old_window not in ids:
            return {"state": "recovered-window-already-absent", "window_id": old_window}
        result = self.close_window(old_window)
        if not result.get("complete"):
            raise HelperError("cleanup-failure", window_id=old_window)
        return {"state": "recovered-owned-window", "window_id": old_window}

    def create_window(self, url: str, timeout: float = 20.0) -> int:
        result = self.eval_chrome(
            """
            (() => {
              const win = Services.ww.openWindow(null, 'chrome://browser/content/browser.xhtml', '_blank', 'chrome,all,dialog=no', null);
              const id = win.docShell ? win.docShell.outerWindowID : null;
              return JSON.stringify({ok: Number.isSafeInteger(id), id});
            })()
            """
        )
        if not isinstance(result, dict) or not result.get("ok") or not isinstance(result.get("id"), int):
            raise HelperError("window-create-failure")
        self.window_id = result["id"]
        marked_url = add_run_marker(url, self.run_token)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            opened = self.eval_chrome(
                f"""
                (() => {{
                  const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                    .find(w => w.docShell && w.docShell.outerWindowID === {self.window_id});
                  if (!win || !win.gBrowser || !win.gBrowserInit || !win.gBrowserInit.delayedStartupFinished) {{
                    return JSON.stringify({{ok:false, state:'starting'}});
                  }}
                  const tab = win.gBrowser.addTab({json.dumps(marked_url)}, {{
                    triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()
                  }});
                  win.gBrowser.selectedTab = tab;
                  return JSON.stringify({{ok:true, context_id:String(tab.linkedBrowser.browsingContext.id), panel:tab.linkedPanel}});
                }})()
                """
            )
            if isinstance(opened, dict) and opened.get("ok"):
                context_id = opened.get("context_id")
                panel = opened.get("panel")
                if not isinstance(context_id, str) or not context_id.isdecimal() or not isinstance(panel, str) or not panel:
                    raise HelperError("owned-context-missing", window_id=self.window_id)
                self.owned_context_id = context_id
                self.owned_tab_panel = panel
                break
            time.sleep(0.25)
        else:
            raise HelperError("window-start-timeout", window_id=self.window_id)

        actors = self.wait_for_actors(timeout)
        self.eval_content("window.name = " + json.dumps(self.run_token) + "; window.name", actors=actors)
        return self.window_id

    def wait_for_actors(self, timeout: float = 20.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            owned_context = getattr(self, "owned_context_id", None)
            panel = getattr(self, "owned_tab_panel", None)
            if panel is not None:
                current = self.eval_chrome(
                    f"""
                    (() => {{
                      const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                        .find(w => w.docShell && w.docShell.outerWindowID === {self.window_id});
                      const tab = win && win.gBrowser && Array.from(win.gBrowser.tabs)
                        .find(t => t.linkedPanel === {json.dumps(panel)});
                      return JSON.stringify({{context_id:tab && String(tab.linkedBrowser.browsingContext.id)}});
                    }})()
                    """
                )
                owned_context = current.get("context_id") if isinstance(current, dict) else None
                if not isinstance(owned_context, str) or not owned_context.isdecimal():
                    raise HelperError("owned-tab-missing", window_id=self.window_id)
                self.owned_context_id = owned_context
            for desc in self.root.list_tabs():
                if owned_context is not None and str(desc.get("browsingContextID", desc.get("browsingContextId", ""))) != owned_context:
                    continue
                tab = self.mod.TabActor(self.client, desc["actor"])
                try:
                    actors = tab.get_target()
                    if "error" in actors:
                        continue
                    if owned_context is not None:
                        return actors
                    raw = self.mod.eval_js_sync(self.client, actors, "window.name", timeout=2)
                    value, error = self.mod._extract_eval_result(raw, self.client)
                    if not error and value == self.run_token:
                        return actors
                    url = str(desc.get("url") or "")
                    if f"obs_chatgpt_run={self.run_token}" in url:
                        return actors
                except Exception:
                    continue
            time.sleep(0.2)
        raise HelperError("selector-timeout", target="owned-tab")

    def eval_content(self, js: str, actors: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
        actors = actors or self.wait_for_actors()
        raw = self.mod.eval_js_sync(self.client, actors, js, timeout=timeout)
        value, error = self.mod._extract_eval_result(raw, self.client)
        if error:
            raise HelperError("dom-evaluation-failure", error_sha256=sha256_text(str(error)))
        if isinstance(value, str) and value[:1] in "[{":
            return json.loads(value)
        return value

    def navigate_owned(self, url: str) -> None:
        if self.window_id is None:
            raise HelperError("owned-window-missing")
        marked = json.dumps(add_run_marker(url, self.run_token))
        result = self.eval_chrome(
            f"""
            (() => {{
              const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                .find(w => w.docShell && w.docShell.outerWindowID === {self.window_id});
              if (!win || !win.gBrowser || !win.gBrowser.selectedBrowser) return JSON.stringify({{ok:false}});
              win.gBrowser.selectedBrowser.loadURI(Services.io.newURI({marked}), {{
                uri: Services.io.newURI({marked}),
                triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()
              }});
              return JSON.stringify({{ok:true}});
            }})()
            """
        )
        if not isinstance(result, dict) or not result.get("ok"):
            raise HelperError("navigation-failure")

    def element_center(self, selector: str) -> tuple[int, int]:
        value = self.eval_content(
            f"""
            (() => {{
              const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const matches = [...document.querySelectorAll({json.dumps(selector)})].filter(visible);
              if (matches.length !== 1) return JSON.stringify({{ok:false,count:matches.length}});
              const rect = matches[0].getBoundingClientRect();
              return JSON.stringify({{
                ok:true,
                x: Math.round(window.mozInnerScreenX + rect.left + rect.width / 2),
                y: Math.round(window.mozInnerScreenY + rect.top + rect.height / 2)
              }});
            }})()
            """
        )
        if not isinstance(value, dict) or not value.get("ok"):
            raise HelperError("selector-drift", target="native-click", observed_count=value.get("count") if isinstance(value, dict) else None)
        return int(value["x"]), int(value["y"])

    def native_pointer_action(self, action: str, x: int, y: int) -> None:
        if self.window_id is None:
            raise HelperError("owned-window-missing")
        if self.route == "mac":
            subprocess.run(
                ["osascript", "-e", 'tell application "Firefox" to activate'],
                capture_output=True,
                timeout=5,
                check=False,
            )
            time.sleep(0.3)
        focused = self.eval_chrome(
            f"""
            (() => {{
              const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                .find(w => w.docShell && w.docShell.outerWindowID === {self.window_id});
              if (!win || !win.gBrowser || !win.gBrowser.selectedBrowser) return JSON.stringify({{ok:false}});
              win.focus();
              win.gBrowser.selectedBrowser.focus();
              return JSON.stringify({{ok:true}});
            }})()
            """
        )
        if not isinstance(focused, dict) or not focused.get("ok"):
            raise HelperError("native-focus-failure")

        if self.route == "ubuntu-primary":
            command = [
                "/workspace/runtime/browser-use/bin/browser-use-primary.sh",
                "--primary",
                "primary-chrome",
                str(self.window_id),
                "--focus-lease",
                action,
                str(x),
                str(y),
            ]
            completed = subprocess.run(command, text=True, capture_output=True, timeout=20, check=False)
            if completed.returncode != 0 or completed.stdout.strip().splitlines()[-1:] != ["ok"]:
                raise HelperError("native-pointer-failure", route=self.route, action=action)
            return

        try:
            from Quartz import (
                CGEventCreateMouseEvent,
                CGEventPost,
                CGEventSetIntegerValueField,
                kCGEventLeftMouseDown,
                kCGEventLeftMouseUp,
                kCGEventMouseMoved,
                kCGHIDEventTap,
                kCGMouseButtonLeft,
                kCGMouseEventClickState,
            )
        except ImportError as exc:
            raise HelperError("native-pointer-dependency-missing", route=self.route) from exc
        point = (x, y)
        if action == "move":
            event = CGEventCreateMouseEvent(None, kCGEventMouseMoved, point, kCGMouseButtonLeft)
            CGEventPost(kCGHIDEventTap, event)
            return
        down = CGEventCreateMouseEvent(None, kCGEventLeftMouseDown, point, kCGMouseButtonLeft)
        up = CGEventCreateMouseEvent(None, kCGEventLeftMouseUp, point, kCGMouseButtonLeft)
        CGEventSetIntegerValueField(down, kCGMouseEventClickState, 1)
        CGEventSetIntegerValueField(up, kCGMouseEventClickState, 1)
        CGEventPost(kCGHIDEventTap, down)
        time.sleep(0.08)
        CGEventPost(kCGHIDEventTap, up)

    def trusted_click(self, selector: str) -> None:
        x, y = self.element_center(selector)
        self.native_pointer_action("move", x, y)
        time.sleep(0.3)
        self.native_pointer_action("click", x, y)

    def native_type(self, text: str) -> None:
        if self.window_id is None:
            raise HelperError("owned-window-missing")
        if self.route == "ubuntu-primary":
            completed = subprocess.run(
                [
                    "/workspace/runtime/browser-use/bin/browser-use-primary.sh",
                    "--primary",
                    "primary-chrome",
                    str(self.window_id),
                    "--focus-lease",
                    "type",
                    text,
                ],
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if completed.returncode != 0 or completed.stdout.strip().splitlines()[-1:] != ["ok"]:
                raise HelperError("native-type-failure", route=self.route)
            return
        try:
            from Quartz import (
                CGEventCreateKeyboardEvent,
                CGEventKeyboardSetUnicodeString,
                CGEventPost,
                kCGHIDEventTap,
            )
        except ImportError as exc:
            raise HelperError("native-type-dependency-missing", route=self.route) from exc
        for chunk in native_unicode_chunks(text):
            down = CGEventCreateKeyboardEvent(None, 0, True)
            up = CGEventCreateKeyboardEvent(None, 0, False)
            CGEventKeyboardSetUnicodeString(down, utf16_code_units(chunk), chunk)
            CGEventPost(kCGHIDEventTap, down)
            CGEventPost(kCGHIDEventTap, up)
            time.sleep(0.02)

    def native_clear_focused_text(self) -> None:
        if self.route != "mac" or self.window_id is None:
            raise HelperError("owned-draft-clear-route-invalid")
        try:
            from Quartz import (
                CGEventCreateKeyboardEvent,
                CGEventPost,
                CGEventSetFlags,
                kCGEventFlagMaskCommand,
                kCGHIDEventTap,
            )
        except ImportError as exc:
            raise HelperError("native-clear-dependency-missing") from exc
        key_a = 0
        key_delete = 51
        command_down = CGEventCreateKeyboardEvent(None, key_a, True)
        command_up = CGEventCreateKeyboardEvent(None, key_a, False)
        CGEventSetFlags(command_down, kCGEventFlagMaskCommand)
        CGEventSetFlags(command_up, kCGEventFlagMaskCommand)
        CGEventPost(kCGHIDEventTap, command_down)
        CGEventPost(kCGHIDEventTap, command_up)
        time.sleep(0.08)
        delete_down = CGEventCreateKeyboardEvent(None, key_delete, True)
        delete_up = CGEventCreateKeyboardEvent(None, key_delete, False)
        CGEventPost(kCGHIDEventTap, delete_down)
        CGEventPost(kCGHIDEventTap, delete_up)
        time.sleep(0.2)

    def trusted_key(self, key: str) -> None:
        if self.window_id is None:
            raise HelperError("owned-window-missing")
        result = self.eval_chrome(
            f"""
            (() => {{
              const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                .find(w => w.docShell && w.docShell.outerWindowID === {self.window_id});
              if (!win || !win.gBrowser || !win.gBrowser.selectedBrowser) return JSON.stringify({{ok:false}});
              const browser = win.gBrowser.selectedBrowser;
              const module = ChromeUtils.importESModule('resource://testing-common/BrowserTestUtils.sys.mjs');
              globalThis.__obsChatgptKey = 'started';
              module.BrowserTestUtils.synthesizeKey({json.dumps(key)}, {{}}, browser)
                .then(() => {{ globalThis.__obsChatgptKey = 'done'; }})
                .catch(error => {{ globalThis.__obsChatgptKey = 'error:' + String(error); }});
              return JSON.stringify({{ok:true}});
            }})()
            """
        )
        if not isinstance(result, dict) or not result.get("ok"):
            raise HelperError("trusted-key-failure")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = self.eval_chrome("String(globalThis.__obsChatgptKey || 'missing')")
            if state == "done":
                return
            if isinstance(state, str) and state.startswith("error:"):
                raise HelperError("trusted-key-failure", error_sha256=sha256_text(state))
            time.sleep(0.1)
        raise HelperError("trusted-key-timeout")

    def mark_element(self, js_expression: str, marker: str) -> str:
        selector = f'[data-obs-chatgpt-target="{marker}"]'
        result = self.eval_content(
            f"""
            (() => {{
              const element = ({js_expression});
              if (!element) return JSON.stringify({{ok:false}});
              element.setAttribute('data-obs-chatgpt-target', {json.dumps(marker)});
              return JSON.stringify({{ok:true}});
            }})()
            """
        )
        if not isinstance(result, dict) or not result.get("ok"):
            raise HelperError("selector-drift", marker=marker)
        return selector

    def click_exact_text(self, text: str, selectors: str, scope: str = "document") -> None:
        marker = uuid.uuid4().hex
        normalized = normalize_visible(text)
        expression = f"""
        (() => {{
          const root = {scope};
          const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
          const norm = s => (s || '').normalize('NFKC').replace(/\\s+/g, ' ').trim();
          const matches = [...root.querySelectorAll({json.dumps(selectors)})]
            .filter(visible)
            .filter(e => norm(e.innerText || e.getAttribute('aria-label') || '') === {json.dumps(normalized)});
          return matches.length === 1 ? matches[0] : null;
        }})()
        """
        selector = self.mark_element(expression, marker)
        self.trusted_click(selector)

    def toggle_menu(self, label: str) -> None:
        clicked = self.eval_content(f"""
        (() => {{
          const matches = [...document.querySelectorAll('button')]
            .filter(e => e.getClientRects().length && e.getAttribute('aria-label') === {json.dumps(label)});
          if (matches.length !== 1) return false;
          for (const type of ['pointerover','pointerenter','pointerdown','mousedown','pointerup','mouseup','click'])
            matches[0].dispatchEvent(new MouseEvent(type, {{bubbles:true,cancelable:true,view:window}}));
          return true;
        }})()
        """)
        if clicked is not True:
            raise HelperError("selector-drift", target="menu-trigger")

    def open_sidebar(self) -> bool:
        """Open a collapsed sidebar. A fresh ChatGPT window can start with it closed, and the profile control that
        identity verification needs lives inside it. Pure layout: it neither sends nor changes anything on the account."""
        clicked = self.eval_content(r"""
        (() => {
          const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
          const matches = [...document.querySelectorAll('button[aria-label]')].filter(visible)
            .filter(e => /^(show|open) sidebar$/i.test((e.getAttribute('aria-label') || '').normalize('NFKC').replace(/\s+/g, ' ').trim()));
          if (!matches.length) return false;
          for (const type of ['pointerover','pointerenter','pointerdown','mousedown','pointerup','mouseup','click'])
            matches[0].dispatchEvent(new MouseEvent(type, {bubbles:true,cancelable:true,view:window}));
          return true;
        })()
        """)
        return clicked is True

    def page_snapshot(self) -> dict[str, Any]:
        value = self.eval_content(
            r"""
            (() => {
              const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const norm = s => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim();
              const unique = values => [...new Set(values.map(norm).filter(Boolean))];
              const url = new URL(location.href);
              const parts = url.pathname.split('/').filter(Boolean);
              const conversationId = parts[0] === 'c' ? parts[1] : (parts[0] === 'g' && parts[2] === 'c' ? parts[3] : null);
              const projectId = parts[0] === 'g' ? parts[1] : null;
              const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
              const profileNodes = [...document.querySelectorAll('[data-testid="accounts-profile-button"],button[aria-label="Open profile menu"]')]
                .filter(visible)
                .filter(e => /open profile menu/i.test(e.getAttribute('aria-label') || ''));
              const associatedMenu = trigger => [...document.querySelectorAll('[role="menu"]')]
                .find(menu => visible(menu) && trigger.id && menu.getAttribute('aria-labelledby') === trigger.id);
              const profileRecords = profileNodes.map(e => {
                const inline = (e.innerText || '').split(/\r?\n/).map(norm).filter(Boolean);
                const menu = associatedMenu(e);
                const header = menu ? menu.querySelector('[data-testid="workspace-switcher-trigger"]') : null;
                const lines = header && visible(header) ? (header.innerText || '').split(/\r?\n/).map(norm).filter(Boolean) : [];
                const legacyInline = e.getAttribute('data-testid') === 'accounts-profile-button' && inline.length > 1;
                return {
                  display: legacyInline ? norm(inline.slice(0, -1).join(' ')) : (lines[0] || ''),
                  plan: legacyInline ? inline[inline.length - 1] : (lines[1] || '')
                };
              });
              const profileValues = unique(profileRecords.map(record => record.display));
              const profilePlanLabels = unique(profileRecords.map(record => record.plan));
              const profileMenuValues = [];
              const pickerNodes = [...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')].filter(visible);
              const modelLabels = unique([...document.querySelectorAll('button[aria-haspopup="menu"].__composer-pill,button[aria-label="Select ChatGPT model"]')]
                .filter(visible).map(e => e.innerText || e.getAttribute('aria-label')));
              const modelMenuLabels = unique(pickerNodes.map(e => associatedMenu(e)).filter(Boolean)
                .map(menu => (menu.innerText || '').split(/\r?\n/).map(norm).filter(Boolean).slice(0, 2).join(' ')));
              const messages = [...document.querySelectorAll('[data-message-id]')].map((e, order) => ({
                order,
                id: e.getAttribute('data-message-id'),
                role: e.getAttribute('data-message-author-role'),
                model_slug: e.getAttribute('data-message-model-slug'),
                turn: e.closest('[data-testid^="conversation-turn"]')?.getAttribute('data-testid') || null,
                text: e.innerText || ''
              }));
              const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
              const toolButtons = dialogs.flatMap(dialog => [...dialog.querySelectorAll('button')]
                .filter(visible)
                .map(e => norm(e.innerText || e.getAttribute('aria-label')))
                .filter(label => /^(allow|allow once|continue|confirm|run|approve)$/i.test(label)));
              const toolContexts = unique(dialogs.filter(dialog => [...dialog.querySelectorAll('button')]
                .some(button => toolButtons.includes(norm(button.innerText || button.getAttribute('aria-label')))))
                .map(dialog => dialog.innerText));
              const loginVisible = [...document.querySelectorAll('a,button')].filter(visible)
                .some(e => /^(log in|sign up)$/i.test(norm(e.innerText || e.getAttribute('aria-label'))));
              const sidebarToggles = [...document.querySelectorAll('button[aria-label]')].filter(visible)
                .filter(e => /^(show|open) sidebar$/i.test(norm(e.getAttribute('aria-label'))));
              const send = [...document.querySelectorAll('button[aria-label="Send"],[data-testid="send-button"][aria-label="Send prompt"]')].find(visible) || null;
              return JSON.stringify({
                href: location.href,
                title: document.title,
                pathname: url.pathname,
                conversation_id: conversationId,
                project_id: projectId,
                composer_present: !!composer,
                composer_editable: !!(composer && composer.isContentEditable),
                composer_aria: composer ? composer.getAttribute('aria-label') : null,
                composer_text: composer ? (() => {
                  if (!composer.innerHTML) return (composer.innerText || '').replace(/\n$/, '');
                  const readback = composer.innerHTML
                    .replace(/<br\s*\/?>(?:\s*)/gi, '\n')
                    .replace(/<\/div>\s*<div[^>]*>/gi, '\n')
                    .replace(/<[^>]*>/g, '')
                    .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'");
                  return readback.replace(/\n$/, '');
                })() : '',
                profile_values: profileValues,
                profile_menu_values: profileMenuValues,
                profile_control_count: profileNodes.length,
                profile_menu_available: profileNodes.length === 1,
                profile_menu_open: profileNodes.some(e => Boolean(associatedMenu(e))),
                profile_plan_labels: profilePlanLabels,
                model_labels: modelLabels,
                model_picker_count: pickerNodes.length,
                model_menu_labels: modelMenuLabels,
                model_power_picker: pickerNodes.some(e => associatedMenu(e)?.querySelector('[data-model-picker-power-slider]')),
                messages,
                stop_present: [...document.querySelectorAll('button[aria-label="Stop"],[data-testid="stop-button"],button[aria-label*="stop generating" i]')].some(visible),
                tool_busy: [...document.querySelectorAll('[aria-busy="true"]')].some(visible),
                body_text: document.body ? document.body.innerText : '',
                tool_confirmation_labels: unique(toolButtons),
                tool_confirmation_contexts: toolContexts,
                login_visible: loginVisible,
                sidebar_toggle_count: sidebarToggles.length,
                send_present: !!send,
                send_disabled: send ? !!send.disabled : null
              });
            })()
            """
        )
        if not isinstance(value, dict):
            raise HelperError("dom-snapshot-invalid")
        return value

    def wait_ready(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_path = None
        while time.monotonic() < deadline:
            self.assert_session_unchanged()
            try:
                snapshot = self.page_snapshot()
            except HelperError:
                time.sleep(0.3)
                continue
            last_path = snapshot.get("pathname")
            if snapshot.get("login_visible") and not snapshot.get("composer_present"):
                raise HelperError("auth-unavailable")
            if snapshot.get("composer_present") and snapshot.get("composer_editable"):
                return snapshot
            time.sleep(0.3)
        raise HelperError("route-unavailable", route=self.route, last_path_sha256=hash_or_none(str(last_path)))

    def close_window(self, window_id: int | None = None) -> dict[str, Any]:
        target = window_id if window_id is not None else self.window_id
        if not isinstance(target, int):
            return {"complete": True, "state": "no-window-created", "window_id": None}
        current_session = self.browser_session_sha256()
        if current_session != self.start_session_sha256:
            return {
                "complete": True,
                "state": "invalidated-by-firefox-restart",
                "window_id": target,
                "browser_session_sha256": current_session,
            }
        before = self.window_ids()
        if target not in before:
            return {
                "complete": True,
                "state": "already-absent-verified",
                "window_id": target,
                "browser_session_sha256": current_session,
            }
        result = self.eval_chrome(
            f"""
            (() => {{
              const win = Array.from(Services.wm.getEnumerator('navigator:browser'))
                .find(w => w.docShell && w.docShell.outerWindowID === {target});
              if (!win) return JSON.stringify({{ok:false}});
              const tabCount = win.gBrowser ? win.gBrowser.tabs.length : null;
              win.close();
              return JSON.stringify({{ok:true, tabCount}});
            }})()
            """
        )
        time.sleep(0.25)
        after = self.window_ids()
        complete = isinstance(result, dict) and result.get("ok") and target not in after
        return {
            "complete": bool(complete),
            "state": "closed" if complete else "cleanup-failure",
            "window_id": target,
            "tabs_closed": result.get("tabCount") if isinstance(result, dict) else None,
            "browser_session_sha256": current_session,
            "baseline_window_ids": self.baseline_window_ids,
            "final_window_ids": after,
        }


class ChatGPTFlow:
    def __init__(self, browser: Browser, pin: dict[str, Any], args: argparse.Namespace) -> None:
        self.browser = browser
        self.pin = pin
        self.args = args
        self.expected_profile = str(pin.get("profile_display_sha256") or "")
        self.expected_model = args.model_label or str(pin.get("expected_model_label") or "")
        self.expected_plan = str(pin.get("plan_label") or "")
        self.allowed_slugs = list(pin.get("allowed_rendered_slugs") or [])
        self.model_check_conversation_url = pin.get("model_check_conversation_url")
        kinds = pin.get("model_pill_page_kinds")
        self.pill_kind_by_shape: dict[str, str] = (
            {str(shape): str(kind) for shape, kind in kinds.items()} if isinstance(kinds, dict) else {}
        )
        if not re.fullmatch(r"[0-9a-f]{64}", self.expected_profile):
            raise HelperError("profile-pin-invalid")
        if not self.expected_model:
            raise HelperError("model-pin-invalid")

    def identity_candidates(self, snapshot: dict[str, Any]) -> list[tuple[str, str]]:
        values = [normalize_visible(str(raw)) for raw in snapshot.get("profile_values", [])]
        return [("accounts-profile-button", sha256_text(value)) for value in values if value]

    def verify_identity(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        if not snapshot.get("profile_control_count") and not snapshot.get("login_visible") and hasattr(self.browser, "page_snapshot"):
            deadline = time.monotonic() + min(float(self.args.timeout), 15.0)
            sidebar_attempts, sidebar_last = 0, None
            while not snapshot.get("profile_control_count") and not snapshot.get("login_visible") and time.monotonic() < deadline:
                if (snapshot.get("sidebar_toggle_count") and hasattr(self.browser, "open_sidebar")
                        and sidebar_attempts < SIDEBAR_OPEN_ATTEMPTS
                        and (sidebar_last is None or time.monotonic() - sidebar_last >= SIDEBAR_OPEN_RETRY_SECONDS)):
                    # The profile control lives in the sidebar, which a fresh (narrow) window starts without.
                    sidebar_attempts += 1
                    sidebar_last = time.monotonic()
                    self.browser.open_sidebar()
                time.sleep(0.3)
                snapshot = self.browser.page_snapshot()
        control_count = int(snapshot.get("profile_control_count") or 0)
        if control_count == 1 and not self.identity_candidates(snapshot) and snapshot.get("profile_menu_available") and not snapshot.get("profile_menu_open"):
            self.browser.toggle_menu("Open profile menu")
            try:
                deadline = time.monotonic() + min(float(self.args.timeout), 5.0)
                while time.monotonic() < deadline:
                    opened = self.browser.page_snapshot()
                    candidates = self.identity_candidates(opened)
                    if opened.get("profile_menu_open") and candidates:
                        wrong_profile = len(candidates) != 1 or candidates[0][1] != self.expected_profile
                        if wrong_profile or opened.get("profile_plan_labels"):
                            return self.verify_identity(opened)
                    time.sleep(0.3)
                raise HelperError("auth-unavailable", reason="profile-menu-identity-not-exposed")
            finally:
                self.browser.toggle_menu("Open profile menu")
        if control_count != 1:
            raise HelperError("auth-unavailable", reason="accounts-profile-button-count", observed_count=control_count)
        candidates = self.identity_candidates(snapshot)
        if len(candidates) != 1:
            raise HelperError("auth-unavailable", reason="profile-identity-not-exposed")
        source, observed = candidates[0]
        if observed != self.expected_profile:
            raise HelperError(
                "account-mismatch",
                expected_profile_sha256=self.expected_profile,
                observed_candidate_sha256=[observed],
            )
        plan_labels = [normalize_visible(str(value)) for value in snapshot.get("profile_plan_labels", []) if normalize_visible(str(value))]
        if plan_labels != [self.expected_plan]:
            raise HelperError(
                "account-mismatch",
                reason="plan-label-mismatch",
                expected_plan=self.expected_plan,
                observed_plan_sha256=[sha256_text(value) for value in plan_labels],
            )
        return {
            "expected_profile_sha256": self.expected_profile,
            "observed_profile_sha256": observed,
            "matched": True,
            "source": source,
            "plan_label": self.expected_plan,
            "raw_identity_retained": False,
        }

    def _model_labels(self, snapshot: dict[str, Any]) -> list[str]:
        return [normalize_visible(str(value)) for value in snapshot.get("model_labels", []) if normalize_visible(str(value))]

    def visible_model(self, snapshot: dict[str, Any]) -> str:
        labels = self._model_labels(snapshot)
        if len(labels) != 1:
            raise HelperError("selector-drift", target="model-label", observed_count=len(labels))
        return labels[0]

    def _visible_model_settled(self, snapshot: dict[str, Any]) -> tuple[dict[str, Any], str]:
        labels = self._model_labels(snapshot)
        if labels:
            if len(labels) != 1:
                raise HelperError("selector-drift", target="model-label", observed_count=len(labels))
            return snapshot, labels[0]
        # Hydration race: wait_ready() returns as soon as the composer is
        # present and editable, but in a fresh window the model pill may not
        # have rendered yet. Bounded re-poll (up to 15s, 0.5s steps); after
        # the grace period the same fail-closed typed state applies.
        deadline = time.monotonic() + min(float(self.args.timeout), 15.0)
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                snapshot = self.browser.page_snapshot()
            except HelperError:
                continue
            labels = self._model_labels(snapshot)
            if labels:
                if len(labels) != 1:
                    raise HelperError("selector-drift", target="model-label", observed_count=len(labels))
                return snapshot, labels[0]
        raise HelperError("selector-drift", target="model-label", observed_count=0)

    def ensure_model(self, snapshot: dict[str, Any]) -> tuple[dict[str, Any], str]:
        snapshot, observed = self._visible_model_settled(snapshot)
        if snapshot.get("model_picker_count") == 1:
            self.browser.toggle_menu("Select ChatGPT model")
            try:
                deadline = time.monotonic() + min(float(self.args.timeout), 5.0)
                while time.monotonic() < deadline:
                    opened = self.browser.page_snapshot()
                    if opened.get("model_power_picker"):
                        return self._ensure_power_picker_pro(snapshot)
                    labels = opened.get("model_menu_labels", [])
                    if labels:
                        available_pro = (len(labels) == 1 and labels[0].endswith(" Pro")
                                         and not self.args.model_label)
                        if labels != [self.expected_model] and not available_pro:
                            raise HelperError("model-drift", expected=self.expected_model, observed=labels)
                        self.verified_picker_label = observed
                        self.current_model_picker = True
                        return snapshot, labels[0]
                    time.sleep(0.1)
                raise HelperError("selector-drift", target="model-menu-label")
            finally:
                self.browser.toggle_menu("Select ChatGPT model")
        if observed == self.expected_model or (observed.endswith(" Pro") and not self.args.model_label):
            return snapshot, observed
        try:
            model_selector = self.browser.mark_element(
                "[...document.querySelectorAll('button[aria-haspopup=menu].__composer-pill')].filter(e => e.getClientRects().length).length === 1 ? [...document.querySelectorAll('button[aria-haspopup=menu].__composer-pill')].filter(e => e.getClientRects().length)[0] : null",
                uuid.uuid4().hex,
            )
            self.browser.trusted_click(model_selector)
            time.sleep(0.3)
            expanded = self.browser.eval_content(
                "JSON.stringify({expanded: document.querySelector('button[aria-haspopup=menu].__composer-pill')?.getAttribute('aria-expanded')})"
            )
            if not isinstance(expanded, dict) or expanded.get("expanded") != "true":
                raise HelperError("selector-drift", target="model-menu-open")
            self.browser.click_exact_text(
                self.expected_model,
                "[role=menuitem][aria-label='Select model']",
                "document",
            )
            time.sleep(0.5)
            refreshed = self.browser.page_snapshot()
            selected = self.visible_model(refreshed)
            if selected != self.expected_model:
                raise HelperError("model-drift", expected=self.expected_model, observed=selected)
            return refreshed, selected
        except HelperError as exc:
            if exc.code == "model-drift":
                raise
            raise HelperError("model-drift", expected=self.expected_model, observed=observed) from exc

    def _ensure_power_picker_pro(self, snapshot: dict[str, Any]) -> tuple[dict[str, Any], str]:
        # The current picker separates model family from the Pro power setting.
        def read_power() -> dict[str, Any]:
            return self.browser.eval_content(r"""
                (() => {
                  const trigger = document.querySelector('button[aria-label="Select ChatGPT model"]');
                  const menu = [...document.querySelectorAll('[role=menu]')]
                    .find(e => e.getClientRects().length && e.getAttribute('aria-labelledby') === trigger?.id);
                  const slider = menu?.querySelector('[role=slider]');
                  return JSON.stringify({announcement: menu?.querySelector('[role=status]')?.textContent,
                    value: slider?.getAttribute('aria-valuenow'), maximum: slider?.getAttribute('aria-valuemax')});
                })()
            """)

        power = read_power()
        if not str(power.get("announcement") or "").startswith("Pro,"):
            selector = self.browser.mark_element(
                "[...document.querySelectorAll('[role=menu] [aria-label=Power]')].find(e => e.getClientRects().length && !e.closest('[inert]')) || null",
                uuid.uuid4().hex,
            )
            self.browser.trusted_click(selector)
            self.browser.trusted_key("KEY_End")
            time.sleep(0.3)
            power = read_power()
        if not str(power.get("announcement") or "").startswith("Pro,") or power.get("value") != power.get("maximum"):
            raise HelperError("model-drift", reason="requested-pro-mode-not-selected", observed=power)
        opened = self.browser.eval_content(r"""
            (() => {
              const e = [...document.querySelectorAll('[role=menu] [data-model-picker-view-toggle]')]
                .find(e => e.getClientRects().length && !e.closest('[inert]'));
              if (!e) return false;
              for (const type of ['pointerover','pointerenter','pointerdown','mousedown','pointerup','mouseup','click'])
                e.dispatchEvent(new MouseEvent(type, {bubbles:true,cancelable:true,view:window}));
              return true;
            })()
        """)
        if not opened:
            raise HelperError("selector-drift", target="model-family-view-toggle")
        time.sleep(0.3)
        families = self.browser.eval_content(r"""
            JSON.stringify([...document.querySelectorAll('[role=menu] [role=menuitemradio]')]
              .filter(e => e.getClientRects().length && !e.closest('[inert]') && e.getAttribute('aria-checked') === 'true')
              .map(e => (e.innerText || '').normalize('NFKC').replace(/\s+/g, ' ').trim()))
        """)
        if not isinstance(families, list) or len(families) != 1 or not families[0]:
            raise HelperError("selector-drift", target="selected-model-family")
        snapshot = self.browser.page_snapshot()
        picker_label = self.visible_model(snapshot)
        if picker_label != "Pro" and not picker_label.endswith(" Pro"):
            raise HelperError("model-drift", reason="pro-button-label-not-settled", observed=picker_label)
        self.verified_picker_label = picker_label
        self.current_model_picker = True
        self.current_model_evidence = {"family": families[0], "mode": "Pro", "power": power,
                                      "scope": "current-visible-family-and-mode", "backend_attestation": False}
        return snapshot, families[0] + " Pro"

    def _pill_kind(self, page_shape: str) -> str:
        if getattr(self, "current_model_picker", False):
            return "model"
        return self.pill_kind_by_shape.get(page_shape, "model")

    def ensure_pill_for_page(self, page_shape: str, snapshot: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        # On conversation pages the composer pill is the model pill, so the
        # expected label must hold (with menu recovery). On root/project-root
        # pages the only composer pill is the thinking-level pill; its value
        # is not the model, so we assert selector stability (exactly one
        # settled pill) instead of a model value, and the account-default
        # model is verified separately in an existing conversation view.
        kind = self._pill_kind(page_shape)
        if kind == "model":
            snapshot, model = self.ensure_model(snapshot)
            return snapshot, model, "model"
        snapshot, label = self._visible_model_settled(snapshot)
        return snapshot, label, "thinking-level"

    def _fill_prompt_dom(self, prompt: str, preserve_prefix: str = "") -> dict[str, Any]:
        prompt_b64 = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
        value = self.browser.eval_content(
            f"""
            (() => {{
              const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
              if (!composer || !composer.isContentEditable) return JSON.stringify({{ok:false,reason:'composer'}});
              const bytes = Uint8Array.from(atob({json.dumps(prompt_b64)}), c => c.charCodeAt(0));
              const text = new TextDecoder().decode(bytes);
              const escapeHtml = value => value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
              const html = text.split('\\n').map(escapeHtml).join('<br>');
              const readText = node => node.nodeType === 3 ? node.nodeValue : node.nodeName === 'BR' ? '\\n' : Array.prototype.map.call(node.childNodes || [], readText).join('');
              const prefix = {json.dumps(preserve_prefix)};
              if (prefix && readText(composer) !== prefix) return JSON.stringify({{ok:false,reason:'app-prefix-mismatch'}});
              composer.focus();
              const range = document.createRange();
              range.selectNodeContents(composer);
              if (prefix) range.collapse(false);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              if (!prefix) document.execCommand('selectAll', false, null);
              const inserted = document.execCommand('insertHTML', false, html);
              const readback = readText(composer);
              const send = [...document.querySelectorAll('button[aria-label="Send"],[data-testid="send-button"][aria-label="Send prompt"]')]
                .find(e => e.getClientRects().length) || null;
              return JSON.stringify({{ok:true,inserted,readback,sendPresent:!!send,sendDisabled:send ? !!send.disabled : null}});
            }})()
            """
        )
        if not isinstance(value, dict) or not value.get("ok"):
            raise HelperError("selector-drift", target="composer")
        readback = str(value.pop("readback", ""))
        prompt = preserve_prefix + prompt
        expected_hash = sha256_text(prompt)
        readback_hash = sha256_text(readback)
        exact = prompt == readback
        diagnostic_projection, private_diagnostic = self._write_prompt_diagnostic(prompt, readback)
        result = {
            "transport": "dom-insert-html",
            "input_length": len(prompt),
            "input_sha256": expected_hash,
            "readback_length": len(readback),
            "readback_sha256": readback_hash,
            "exact_match": exact,
            "send_present": value.get("sendPresent"),
            "send_disabled": value.get("sendDisabled"),
            "diagnostic_projection": diagnostic_projection,
            "private_diagnostic": private_diagnostic,
            "raw_prompt_retained": False,
        }
        if not exact:
            raise HelperError("prompt-readback-mismatch", prompt=result)
        return result

    def _write_prompt_diagnostic(self, prompt: str, readback: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        private, projection = text_diagnostic(prompt, readback)
        path = getattr(self.args, "private_diagnostic_file", None)
        if not path:
            return projection, None
        receipt = write_private_text(Path(path), json.dumps(private, indent=2, sort_keys=True))
        return projection, receipt

    def _write_prefill_diagnostic(
        self,
        current: str,
        branch: str,
        *,
        proof: dict[str, Any] | None = None,
        clear_attempted: bool = False,
        clear_verified: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        private = {
            "schema": "obs.chatgpt-web.private-prefill-diagnostic.v1",
            "branch": branch,
            "current_length": len(current),
            "current_sha256": sha256_text(current),
            "proof_sha256": proof.get("proof_sha256") if proof else None,
            "expected_owned_length": OWNED_DRAFT_LENGTH,
            "expected_owned_sha256": OWNED_DRAFT_SHA256,
            "prior_receipt_sha256": OWNED_DRAFT_RECEIPT_SHA256,
            "clear_attempted": clear_attempted,
            "clear_verified": clear_verified,
            "raw_text_retained": False,
        }
        projection = dict(private)
        projection.pop("schema")
        path = getattr(self.args, "private_prefill_diagnostic_file", None)
        if not path:
            return projection, None
        receipt = write_private_text(Path(path), json.dumps(private, indent=2, sort_keys=True))
        return projection, receipt

    def _prepare_native_composer(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        initial = self.browser.eval_content(
            r"""
            (() => {
              const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
              if (!composer || !composer.isContentEditable) return JSON.stringify({ok:false});
              return JSON.stringify({ok:true, readback:(composer.innerText || '').replace(/\n$/, '')});
            })()
            """
        )
        if not isinstance(initial, dict) or not initial.get("ok"):
            raise HelperError("selector-drift", target="composer")
        current = str(initial.get("readback") or "")
        if not current:
            return self._write_prefill_diagnostic(current, "empty-no-clear")

        proof: dict[str, Any] | None = None
        proof_path = getattr(self.args, "owned_draft_proof_file", None)
        if proof_path:
            try:
                proof = validate_owned_draft_proof(load_json(Path(proof_path)))
            except HelperError:
                proof = None
        if not (
            proof
            and len(current) == OWNED_DRAFT_LENGTH
            and sha256_text(current) == OWNED_DRAFT_SHA256
        ):
            projection, receipt = self._write_prefill_diagnostic(
                current,
                "unknown-draft-rejected",
                proof=proof,
            )
            raise HelperError(
                "unknown-draft-present",
                prefill={
                    "diagnostic_projection": projection,
                    "private_prefill_diagnostic": receipt,
                    "mutation_performed": False,
                    "raw_text_retained": False,
                },
            )

        selector = self.browser.mark_element(
            "[...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')].filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden').length === 1 ? [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')].filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')[0] : null",
            uuid.uuid4().hex,
        )
        self.browser.trusted_click(selector)
        self.browser.native_clear_focused_text()
        deadline = time.monotonic() + 3.0
        cleared = False
        while time.monotonic() < deadline:
            state = self.browser.eval_content(
                r"""
                (() => {
                  const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
                  if (!composer || !composer.isContentEditable) return JSON.stringify({ok:false});
                  return JSON.stringify({ok:true, readback:(composer.innerText || '').replace(/\n$/, '')});
                })()
                """
            )
            if isinstance(state, dict) and state.get("ok") and not str(state.get("readback") or ""):
                cleared = True
                break
            time.sleep(0.1)
        projection, receipt = self._write_prefill_diagnostic(
            current,
            "owned-draft-cleared" if cleared else "owned-draft-clear-failed",
            proof=proof,
            clear_attempted=True,
            clear_verified=cleared,
        )
        if not cleared:
            raise HelperError(
                "owned-draft-clear-failure",
                prefill={
                    "diagnostic_projection": projection,
                    "private_prefill_diagnostic": receipt,
                    "raw_text_retained": False,
                },
            )
        return projection, receipt

    def _fill_prompt_native(self, prompt: str) -> dict[str, Any]:
        prefill_projection, private_prefill_diagnostic = self._prepare_native_composer()
        selector = self.browser.mark_element(
            "[...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')].filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden').length === 1 ? [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')].filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')[0] : null",
            uuid.uuid4().hex,
        )
        self.browser.trusted_click(selector)
        prompt_b64 = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
        inserted = self.browser.eval_content(
            f"""
            (() => {{
              const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
              if (!composer || !composer.isContentEditable) return JSON.stringify({{ok:false}});
              const bytes = Uint8Array.from(atob({json.dumps(prompt_b64)}), c => c.charCodeAt(0));
              const text = new TextDecoder().decode(bytes);
              const escapeHtml = value => value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
              const html = text.split('\\n').map(escapeHtml).join('<br>');
              composer.focus();
              const range = document.createRange();
              range.selectNodeContents(composer);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              document.execCommand('selectAll', false, null);
              const inserted = document.execCommand('insertHTML', false, html);
              return JSON.stringify({{ok:true,inserted}});
            }})()
            """
        )
        if not isinstance(inserted, dict) or not inserted.get("inserted"):
            self.browser.native_type(prompt)

        deadline = time.monotonic() + min(float(self.args.timeout), 10.0)
        last_readback: str | None = None
        stable_polls = 0
        value: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            current = self.browser.eval_content(
                r"""
                (() => {
                  const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
                  if (!composer || !composer.isContentEditable) return JSON.stringify({ok:false});
                  const readText = node => node.nodeType === 3 ? node.nodeValue : node.nodeName === 'BR' ? '\n' : Array.prototype.map.call(node.childNodes || [], readText).join('');
                  const readback = readText(composer);
                  const send = [...document.querySelectorAll('button[aria-label="Send"],[data-testid="send-button"][aria-label="Send prompt"]')]
                    .find(e => e.getClientRects().length) || null;
                  return JSON.stringify({ok:true,readback,sendPresent:!!send,sendDisabled:send ? !!send.disabled : null});
                })()
                """
            )
            if not isinstance(current, dict) or not current.get("ok"):
                raise HelperError("selector-drift", target="composer-after-native-fill")
            readback = str(current.get("readback") or "")
            if readback == prompt:
                value = current
                break
            if readback == last_readback:
                stable_polls += 1
            else:
                stable_polls = 0
                last_readback = readback
            if len(readback) >= len(prompt) and stable_polls >= 1:
                value = current
                break
            time.sleep(0.1)
        if value is None:
            value = {"readback": last_readback or "", "sendPresent": False, "sendDisabled": None}

        readback = str(value.get("readback") or "")
        diagnostic_projection, private_diagnostic = self._write_prompt_diagnostic(prompt, readback)
        result = {
            "transport": "native-trusted-unicode",
            "input_length": len(prompt),
            "input_sha256": sha256_text(prompt),
            "input_utf8_bytes": len(prompt.encode("utf-8")),
            "readback_length": len(readback),
            "readback_sha256": sha256_text(readback),
            "readback_utf8_bytes": len(readback.encode("utf-8")),
            "exact_match": prompt == readback,
            "send_present": value.get("sendPresent"),
            "send_disabled": value.get("sendDisabled"),
            "prefill_diagnostic_projection": prefill_projection,
            "private_prefill_diagnostic": private_prefill_diagnostic,
            "diagnostic_projection": diagnostic_projection,
            "private_diagnostic": private_diagnostic,
            "raw_prompt_retained": False,
        }
        if prompt != readback:
            raise HelperError("prompt-readback-mismatch", prompt=result)
        return result

    def fill_prompt(self, prompt: str, *, preserve_prefix: str = "") -> dict[str, Any]:
        self.rendered_tracker = None
        if hasattr(self.browser, "page_snapshot"):
            baseline = self.browser.page_snapshot()
            if "body_text" in baseline:
                parsed = parse_chatgpt_url(baseline["href"], {"root", "project-root", "conversation", "project-conversation"})
                self.rendered_tracker = RenderedCompletionTracker(
                    preserve_prefix + prompt, baseline["body_text"], self.args.stable_seconds, parsed["conversation_id"]
                )
        if getattr(self.browser, "route", None) == "mac":
            return self._fill_prompt_native(prompt)
        return self._fill_prompt_dom(prompt, preserve_prefix)

    def wait_send_ready(self, prompt: str, timeout: float | None = None, page_shape: str = "conversation") -> dict[str, Any]:
        wait_seconds = min(float(timeout if timeout is not None else self.args.timeout), 5.0)
        deadline = time.monotonic() + wait_seconds
        polls = 0
        started = time.monotonic()
        prompt_sha256 = sha256_text(prompt)
        while time.monotonic() < deadline:
            value = self.browser.eval_content(
                f"""
                (() => {{
                  const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
                  const norm = s => (s || '').normalize('NFKC').replace(/\\s+/g, ' ').trim();
                  const composers = [...document.querySelectorAll('#prompt-textarea,[contenteditable=true]')]
                .filter(e => e.isContentEditable && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const composer = composers.length === 1 ? composers[0] : null;
                  const readText = node => node.nodeType === 3 ? node.nodeValue : node.nodeName === 'BR' ? '\\n' : Array.prototype.map.call(node.childNodes || [], readText).join('');
                  const readback = composer ? readText(composer) : null;
                  const sendButtons = [...document.querySelectorAll('button[aria-label="Send"],[data-testid="send-button"][aria-label="Send prompt"]')].filter(visible);
                  const modelLabels = [...document.querySelectorAll('button[aria-haspopup="menu"].__composer-pill,button[aria-label="Select ChatGPT model"]')]
                    .filter(visible).map(e => norm(e.innerText || e.getAttribute('aria-label'))).filter(Boolean);
                  return JSON.stringify({{
                    composerPresent: !!composer,
                    readback,
                    sendCount: sendButtons.length,
                    sendDisabled: sendButtons.length === 1 ? !!sendButtons[0].disabled : null,
                    modelLabels
                  }});
                }})()
                """
            )
            polls += 1
            if not isinstance(value, dict) or not value.get("composerPresent"):
                raise HelperError("selector-drift", target="composer-after-fill")
            readback = str(value.get("readback") or "")
            if readback != prompt:
                raise HelperError(
                    "prompt-readback-mismatch",
                    prompt={
                        "input_length": len(prompt),
                        "input_sha256": prompt_sha256,
                        "readback_length": len(readback),
                        "readback_sha256": sha256_text(readback),
                        "exact_match": False,
                        "raw_prompt_retained": False,
                    },
                )
            send_count = int(value.get("sendCount") or 0)
            if send_count > 1:
                raise HelperError("selector-drift", target="send-button", observed_count=send_count)
            if send_count == 1 and value.get("sendDisabled") is False:
                labels = [normalize_visible(str(label)) for label in value.get("modelLabels", [])]
                if len(labels) != 1:
                    raise HelperError("selector-drift", target="model-label-before-send", observed_count=len(labels))
                kind = self._pill_kind(page_shape)
                # On root/project-root composers the single visible pill is the
                # thinking-level pill, not the model pill; only conversation
                # composers require the value to equal the pinned model label.
                verified_picker = getattr(self, "verified_picker_label", None)
                if kind == "model" and labels[0] not in {self.expected_model, verified_picker}:
                    raise HelperError("model-drift", expected=self.expected_model, observed=labels[0])
                return {
                    "ready": True,
                    "poll_count": polls,
                    "waited_ms": int((time.monotonic() - started) * 1000),
                    "visible_model_label": labels[0],
                    "visible_pill_kind": kind,
                    "readback_sha256": prompt_sha256,
                    "refilled": False,
                }
            time.sleep(0.1)
        raise HelperError(
            "selector-timeout",
            target="send-button",
            timeout_seconds=wait_seconds,
            poll_count=polls,
            prompt_sha256=prompt_sha256,
        )

    def wait_ready_for_shapes(self, timeout: float, allowed_shapes: set[str]) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_path = None
        while time.monotonic() < deadline:
            assert_session = getattr(self.browser, "assert_session_unchanged", None)
            if assert_session is not None:
                assert_session()
            try:
                snapshot = self.browser.page_snapshot()
                last_path = snapshot.get("pathname")
                if snapshot.get("login_visible") and not snapshot.get("composer_present"):
                    raise HelperError("auth-unavailable")
                parse_chatgpt_url(snapshot["href"], allowed_shapes)
            except HelperError as error:
                if error.code == "auth-unavailable":
                    raise
                time.sleep(0.1)
                continue
            if snapshot.get("composer_present", True) and snapshot.get("composer_editable", True):
                return snapshot
            time.sleep(0.1)
        raise HelperError("route-unavailable", route=self.browser.route, last_path_sha256=hash_or_none(str(last_path)))

    def run_preflight(self, prompt: str) -> dict[str, Any]:
        prompt_receipt = self.fill_prompt(prompt)
        prompt_receipt["send_ready"] = self.wait_send_ready(prompt, page_shape="root")
        snapshot = self.browser.page_snapshot()
        parsed = parse_chatgpt_url(snapshot["href"], {"root"})
        if snapshot.get("messages") or snapshot.get("conversation_id") or snapshot.get("project_id"):
            raise HelperError(
                "preflight-mutated-conversation",
                observed_message_count=len(snapshot.get("messages", [])),
            )
        final_readback = str(snapshot.get("composer_text") or "")
        if final_readback != prompt:
            projection, private_diagnostic = self._write_prompt_diagnostic(prompt, final_readback)
            raise HelperError(
                "prompt-readback-mismatch",
                reason="preflight-final-readback",
                prompt={
                    "diagnostic_projection": projection,
                    "private_diagnostic": private_diagnostic,
                    "raw_prompt_retained": False,
                },
            )
        return {
            "prompt": prompt_receipt,
            "url": sanitize_url(parsed),
            "preflight": {
                "send_called": False,
                "conversation_created": False,
                "response_file_written": False,
                "handoff_file_written": False,
                "private_diagnostic_file_written": bool(prompt_receipt.get("private_diagnostic")),
                "private_prefill_diagnostic_file_written": bool(prompt_receipt.get("private_prefill_diagnostic")),
                "durable_mismatch_projection_contains_raw_text": False,
                "connector_action": False,
                "tool_action": False,
                "device_action": False,
                "nonce_consumed": False,
                "message_count": 0,
            },
        }

    def send_prompt(self) -> None:
        if getattr(self.browser, "route", None) == "ubuntu-primary":
            tracker = getattr(self, "rendered_tracker", None)
            if tracker is not None and tracker.conversation_id:
                snapshot = self.browser.page_snapshot()
                current = parse_chatgpt_url(snapshot["href"], {"conversation", "project-conversation"})
                if current["conversation_id"] != tracker.conversation_id:
                    raise HelperError("stale-url", reason="wrong-conversation-before-send")
            sent = self.browser.eval_content("""
            (() => {
              const buttons = [...document.querySelectorAll('button[aria-label="Send"],[data-testid="send-button"][aria-label="Send prompt"]')]
                .filter(e => e.getClientRects().length && !e.disabled && getComputedStyle(e).visibility !== 'hidden');
              if (buttons.length !== 1) return false;
              buttons[0].click();
              return true;
            })()
            """)
            if sent is not True:
                raise HelperError("selector-drift", target="send-button")
            return
        selector = self.browser.mark_element(
            "[...document.querySelectorAll('button[aria-label=Send],[data-testid=send-button][aria-label=\"Send prompt\"]')].filter(e => e.getClientRects().length && !e.disabled).length === 1 ? [...document.querySelectorAll('button[aria-label=Send],[data-testid=send-button][aria-label=\"Send prompt\"]')].filter(e => e.getClientRects().length && !e.disabled)[0] : null",
            uuid.uuid4().hex,
        )
        self.browser.trusted_click(selector)

    def handle_tool_confirmation(self, snapshot: dict[str, Any], already_allowed: bool) -> tuple[bool, dict[str, Any] | None]:
        labels = [normalize_visible(str(value)) for value in snapshot.get("tool_confirmation_labels", [])]
        if not labels:
            return already_allowed, None
        contexts = [normalize_visible(str(value)) for value in snapshot.get("tool_confirmation_contexts", [])]
        expected_tool = normalize_visible(getattr(self.args, "expected_tool_label", None))
        evidence = {
            "present": True,
            "label_sha256": [sha256_text(label) for label in labels],
            "context_sha256": [sha256_text(context) for context in contexts],
            "expected_tool_label": expected_tool or None,
            "raw_label_retained": False,
            "raw_context_retained": False,
        }
        if self.args.tool_confirmation == "allow-once" and not expected_tool:
            raise HelperError("tool-confirmation-mismatch", reason="expected-tool-label-required", tool_confirmation=evidence)
        if expected_tool and not any(expected_tool in context for context in contexts):
            raise HelperError("tool-confirmation-mismatch", reason="expected-tool-not-in-dialog", tool_confirmation=evidence)
        if self.args.tool_confirmation != "allow-once" or already_allowed:
            raise HelperError("tool-confirmation-required", tool_confirmation=evidence)
        preferred = next((label for label in labels if label.lower() in {"allow once", "allow", "continue", "confirm", "run", "approve"}), None)
        if not preferred:
            raise HelperError("tool-confirmation-required", tool_confirmation=evidence)
        self.browser.click_exact_text(preferred, "[role=dialog] button", "document")
        evidence["action"] = "allowed-once"
        return True, evidence

    def wait_send_accepted(self, prompt: str, prompt_sha256: str, timeout: float = DETACH_ACCEPT_TIMEOUT) -> tuple[dict[str, Any], dict[str, Any]]:
        """Detached send (vault-y0j4): prove the provider accepted THIS prompt before
        the owned window is closed and the account lock released.

        Accepted means: the page is on a real (non-temporary) conversation URL and
        this run's own prompt is rendered exactly once more than at fill time
        (rendered-text route) or present as a user message node. Anything short of
        that raises ``detach-send-unconfirmed`` with ``send_may_have_completed``
        so the caller reconciles instead of resending.
        """
        deadline = time.monotonic() + timeout
        polls = 0
        while time.monotonic() < deadline:
            self.browser.assert_session_unchanged()
            snapshot = self.browser.page_snapshot()
            polls += 1
            path = urlsplit(snapshot["href"]).path
            temporary = re.fullmatch(r"/c/local-chatgpt(?:%3[aA]|:)[0-9a-f-]{36}", path) is not None
            parsed = None
            if not temporary:
                try:
                    parsed = parse_chatgpt_url(snapshot["href"], {"conversation", "project-conversation"})
                except HelperError:
                    parsed = None
            if parsed and parsed.get("conversation_id"):
                own = False
                nodes = snapshot.get("messages") or []
                if nodes:
                    own = any(n.get("role") == "user" and sha256_text(str(n.get("text") or "")) == prompt_sha256 for n in nodes)
                tracker = getattr(self, "rendered_tracker", None)
                if not own and tracker is not None:
                    own = tracker.own_echo_present(str(snapshot.get("body_text") or ""))
                if own:
                    return snapshot, {
                        "accepted": True,
                        "poll_count": polls,
                        "generating_at_detach": bool(snapshot.get("stop_present")),
                        "evidence": "real-conversation-url-and-own-prompt-rendered",
                    }
            time.sleep(0.5)
        raise HelperError("detach-send-unconfirmed", send_may_have_completed=True, polls=polls, timeout_seconds=timeout)

    def wait_completion(self, prompt_sha256: str, nonce: str | None) -> tuple[dict[str, Any], str, list[dict[str, Any]], dict[str, Any]]:
        deadline = time.monotonic() + self.args.timeout
        tracker = CompletionTracker(self.args.stable_seconds)
        # allow-once is turn-scoped: a detached turn's earlier collect may already
        # have spent it (persisted in the pending record), so a later collect of
        # the same turn starts from that state instead of re-arming the click.
        tool_allowed = bool(getattr(self, "tool_allowed_initial", False))
        self.tool_allowed_used = False
        tool_receipt: dict[str, Any] = {"present": False, "action": "none"}
        polls = 0
        while time.monotonic() < deadline:
            self.browser.assert_session_unchanged()
            snapshot = self.browser.page_snapshot()
            polls += 1
            tool_allowed, observed_tool = self.handle_tool_confirmation(snapshot, tool_allowed)
            if observed_tool:
                tool_receipt = observed_tool
                if observed_tool.get("action") == "allowed-once":
                    self.tool_allowed_used = True
                time.sleep(0.3)
                continue
            rendered_tracker = getattr(self, "rendered_tracker", None)
            if not snapshot.get("messages") and rendered_tracker is not None:
                answer = rendered_tracker.observe(snapshot, time.monotonic())
                if answer is not None:
                    selected_nodes = [{"role": "assistant", "text": answer, "order": 0}]
                    return snapshot, answer, selected_nodes, {
                        "stop_absent": True,
                        "stable_second_poll": True,
                        "stable_seconds": self.args.stable_seconds,
                        "poll_count": polls,
                        "tool_confirmation": tool_receipt,
                        "extraction": "task-bound-rendered-text",
                    }
                time.sleep(min(0.5, max(0.1, self.args.stable_seconds / 3)))
                continue
            try:
                answer, selected_nodes = canonical_assistant_answer(snapshot.get("messages", []), prompt_sha256)
            except HelperError as exc:
                if exc.code not in {"prompt-node-not-found", "assistant-response-missing", "assistant-response-empty"}:
                    raise
                time.sleep(0.35)
                continue
            if tracker.observe(snapshot, time.monotonic()):
                return snapshot, answer, selected_nodes, {
                    "stop_absent": not snapshot.get("stop_present"),
                    "stable_second_poll": True,
                    "stable_seconds": self.args.stable_seconds,
                    "poll_count": polls,
                    "tool_confirmation": tool_receipt,
                }
            time.sleep(min(0.5, max(0.1, self.args.stable_seconds / 3)))
        raise HelperError("timeout", timeout_seconds=self.args.timeout, polls=polls)

    def prepare_base(self, url: str) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any] | None]:
        target_shape = parse_chatgpt_url(url, {"root", "conversation", "project-root", "project-conversation"})["shape"]
        self.browser.create_window(url, timeout=WINDOW_READY_TIMEOUT_CAP)
        snapshot = self.wait_ready_for_shapes(min(self.args.timeout, WINDOW_READY_TIMEOUT_CAP), {target_shape})
        identity = self.verify_identity(snapshot)
        parsed = parse_chatgpt_url(snapshot["href"], {"root", "conversation", "project-root", "project-conversation"})
        page_shape = parsed["shape"]
        if page_shape in {"root", "project-root"} and self.model_check_conversation_url:
            return self._prepare_base_out_and_back(url, snapshot, identity)
        snapshot, model, _kind = self.ensure_pill_for_page(page_shape, snapshot)
        return snapshot, identity, model, None

    def _prepare_base_out_and_back(self, url: str, snapshot: dict[str, Any], identity: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
        # The model pill only renders in existing-conversation composers. For a
        # root/project-root target, temporarily navigate the same owned window to
        # the pinned conversation, verify/set the account-default model there
        # (where ensure_model's menu recovery is meaningful), then return to the
        # target page and settle its thinking-level pill.
        self.browser.navigate_owned(str(self.model_check_conversation_url))
        check_snapshot = self.wait_ready_for_shapes(min(self.args.timeout, WINDOW_READY_TIMEOUT_CAP), {"conversation", "project-conversation"})
        check_identity = self.verify_identity(check_snapshot)
        check_snapshot, model = self.ensure_model(check_snapshot)
        check_parsed = parse_chatgpt_url(check_snapshot["href"], {"conversation", "project-conversation"})
        self.browser.navigate_owned(url)
        returned = self.wait_ready_for_shapes(min(self.args.timeout, WINDOW_READY_TIMEOUT_CAP), {parse_chatgpt_url(url, {"root", "conversation", "project-root", "project-conversation"})["shape"]})
        returned, thinking_label = self._visible_model_settled(returned)
        model_check = {
            "scope": "existing-conversation-view",
            "url": sanitize_url(check_parsed),
            "identity_matched": check_identity["matched"],
            "expected_visible_label": self.expected_model,
            "visible_label": model,
            "matches_expected": model == self.expected_model,
            "composer_pill": {"label": thinking_label, "kind": "thinking-level"},
        }
        return returned, identity, model, model_check

    def create_project(self, project_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        new_project = self.browser.mark_element(
            "[...document.querySelectorAll('button[aria-label=\"New project\"]')].filter(e => e.getClientRects().length).length === 1 ? [...document.querySelectorAll('button[aria-label=\"New project\"]')].filter(e => e.getClientRects().length)[0] : null",
            uuid.uuid4().hex,
        )
        self.browser.trusted_click(new_project)
        time.sleep(0.4)
        project_input = self.browser.mark_element(
            "document.querySelector('#project-name') && document.querySelector('#project-name').getClientRects().length ? document.querySelector('#project-name') : null",
            uuid.uuid4().hex,
        )
        self.browser.trusted_click(project_input)
        self.browser.native_type(project_name)
        time.sleep(0.3)
        state = self.browser.eval_content(
            r"""
            (() => {
              const input = document.querySelector('#project-name');
              const visible = e => !!(e && e.getClientRects().length);
              const create = [...document.querySelectorAll('button')]
                .filter(visible)
                .find(e => (e.innerText || '').normalize('NFKC').replace(/\s+/g, ' ').trim() === 'Create project');
              return JSON.stringify({value: input ? input.value : null, createPresent: !!create, createDisabled: create ? !!create.disabled : null});
            })()
            """
        )
        if not isinstance(state, dict) or normalize_visible(state.get("value")) != normalize_visible(project_name):
            raise HelperError("project-name-readback-mismatch")
        if not state.get("createPresent") or state.get("createDisabled"):
            raise HelperError("selector-drift", target="project-create-button")
        self.browser.click_exact_text("Create project", "button", "document")

        deadline = time.monotonic() + min(self.args.timeout, WINDOW_READY_TIMEOUT_CAP)
        while time.monotonic() < deadline:
            snapshot = self.browser.page_snapshot()
            try:
                parsed = parse_chatgpt_url(snapshot["href"], {"project-root"})
            except HelperError:
                time.sleep(0.3)
                continue
            expected_aria = normalize_visible(f"New chat in {project_name}")
            observed_aria = normalize_visible(snapshot.get("composer_aria"))
            expected_title = normalize_visible(f"ChatGPT - {project_name}")
            observed_title = normalize_visible(snapshot.get("title"))
            if observed_aria != expected_aria or observed_title != expected_title or snapshot.get("messages"):
                raise HelperError(
                    "project-mismatch",
                    expected_name_sha256=sha256_text(normalize_visible(project_name)),
                    observed_composer_sha256=hash_or_none(observed_aria),
                    observed_title_sha256=hash_or_none(observed_title),
                    observed_message_count=len(snapshot.get("messages", [])),
                )
            return snapshot, parsed
        raise HelperError("timeout", target="project-route")


def write_private_text(path: Path, text: str) -> dict[str, Any]:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = text if not text or text.endswith("\n") else text + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, RESPONSE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        os.chmod(path, RESPONSE_FILE_MODE)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return {
        "path": str(path),
        "sha256": sha256_text(payload),
        "length": len(payload),
        "logical_text_sha256": sha256_text(text),
        "logical_text_length": len(text),
        "mode": "0600",
    }


def write_response(path: Path, text: str) -> dict[str, Any]:
    return write_private_text(path, text)


def direct_limit_posture() -> dict[str, Any]:
    return {
        "exposure": "not-inspected-by-helper",
        "classification": "unmeasurable",
        "numeric_claim": None,
        "rule": "A successful turn or missing meter does not imply unlimited access, remaining messages, or a reset time.",
    }


def rendered_slug_receipt(selected_nodes: Iterable[dict[str, Any]], allowed: list[str]) -> dict[str, Any]:
    slugs = [str(node.get("model_slug")) for node in selected_nodes if node.get("model_slug")]
    unique = list(dict.fromkeys(slugs))
    allowed_match = all(slug in allowed for slug in unique) if allowed and unique else None
    return {
        "rendered_slugs": unique,
        "allowed_rendered_slugs": allowed,
        "allowed_match": allowed_match,
        "claim_scope": "rendered-ui-evidence-only",
        "backend_attestation": False,
    }


def receipt_has_forbidden_raw_fields(value: Any, path: str = "") -> list[str]:
    forbidden_keys = {
        "text",
        "prompt_text",
        "response_text",
        "body_text",
        "profile_display",
        "account_id",
        "email",
        "cookie",
        "token",
        "oauth",
        "conversation_id",
        "project_id",
        "message_id",
        "href",
        "owner_token",
        "verification_key",
        "hmac_key",
        "lease_key",
        "external_lease_key",
    }
    sensitive_hash_keys = {
        "owner_token_sha256",
        "ubuntu_mutex_owner_token_sha256",
        "verification_key_sha256",
        "hmac_key_sha256",
        "lease_key_sha256",
        "external_lease_key_sha256",
        "lease_nonce_sha256",
        "lease_signature_sha256",
    }
    hits: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key in forbidden_keys:
                hits.append(child_path)
            elif key in sensitive_hash_keys and (
                not isinstance(child, str) or not re.fullmatch(r"[0-9a-f]{64}", child)
            ):
                hits.append(child_path)
            hits.extend(receipt_has_forbidden_raw_fields(child, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            hits.extend(receipt_has_forbidden_raw_fields(child, f"{path}[{index}]"))
    return hits


def enforce_receipt_redaction(receipt: dict[str, Any], operation: str) -> dict[str, Any]:
    forbidden = receipt_has_forbidden_raw_fields(receipt)
    if not forbidden:
        return receipt
    return {
        "schema": SCHEMA,
        "operation": operation,
        "terminal_state": "receipt-redaction-failure",
        "ended_at": utc_now(),
        "error": {
            "code": "receipt-redaction-failure",
            "field_path_sha256": [sha256_text(path) for path in forbidden],
        },
    }


def detach_after_send(
    flow: "ChatGPTFlow",
    args: argparse.Namespace,
    prompt_sha: str,
    *,
    start_parsed: dict[str, Any],
    expected_conversation: str | None,
    expected_project: str | None,
    expected_project_route: str | None,
    identity: dict[str, Any],
    model: str,
    model_check: dict[str, Any] | None,
    prompt_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Finish a detached send: prove acceptance, write handoff + pending record.

    The caller's ``finally`` closes the owned window and releases the account
    lock, so other web delegations can run while the provider generates.
    """
    prompt = read_prompt(args.prompt_file, args.stdin) if args.prompt_file else None
    if prompt is None:
        raise HelperError("detach-requires-prompt-file")
    snapshot, acceptance = flow.wait_send_accepted(prompt, prompt_sha)
    parsed = parse_chatgpt_url(snapshot["href"], {"conversation", "project-conversation"})
    if args.operation == "new" and parsed.get("conversation_id") == start_parsed.get("conversation_id"):
        raise HelperError("stale-url", reason="new-chat-did-not-create-conversation", send_may_have_completed=True)
    if args.operation == "follow-up":
        if parsed.get("conversation_id") != expected_conversation:
            raise HelperError("stale-url", reason="follow-up-conversation-changed", send_may_have_completed=True)
        if parsed.get("project_id") != expected_project or parsed.get("project_route_segment") != expected_project_route:
            raise HelperError("project-mismatch", reason="follow-up-project-changed", send_may_have_completed=True)
    parts = urlsplit(snapshot["href"])
    canonical_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    handoff_receipt = None
    if args.operation == "new":
        handoff_receipt = write_private_text(Path(args.conversation_handoff_file), canonical_url)
    tracker = getattr(flow, "rendered_tracker", None)
    pending = {
        "schema": PENDING_SCHEMA,
        "operation": args.operation,
        "owner": args.owner,
        "conversation_url": canonical_url,
        "prompt_file": str(Path(args.prompt_file).expanduser().resolve()),
        "prompt_sha256": prompt_sha,
        "nonce": args.nonce,
        "baseline_echo_count": tracker.baseline_echoes() if tracker is not None else None,
        "sent_at": utc_now(),
        "tool_confirmation": args.tool_confirmation,
        "expected_tool_label": args.expected_tool_label,
    }
    pending_receipt = write_private_text(Path(args.pending_file), json.dumps(pending, sort_keys=True))
    result = {
        "identity": identity,
        "model": {
            "expected_visible_label": flow.expected_model,
            "visible_label": model,
            "matches_expected": model == flow.expected_model,
            "current_selection": getattr(flow, "current_model_evidence", None),
        },
        "url": sanitize_url(parsed),
        "conversation_handoff": handoff_receipt,
        "pending_turn": pending_receipt,
        "prompt": prompt_receipt,
        "send_acceptance": acceptance,
        "lock_released_before_answer": True,
    }
    if model_check:
        result["model_check"] = model_check
    return result


def collect_pending(
    flow: "ChatGPTFlow",
    browser: "Browser",
    mutex: Any,
    args: argparse.Namespace,
    base_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Re-open a detached turn's own conversation and read it fail-closed.

    Returns ``_terminal_state: pending`` (no answer written) while the answer is
    still generating or not yet stable inside this collect's timeout.
    """
    try:
        pending = json.loads(Path(args.pending_file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HelperError("pending-file-invalid") from exc
    if not isinstance(pending, dict) or pending.get("schema") != PENDING_SCHEMA:
        raise HelperError("pending-file-invalid", reason="schema")
    if not pending.get("prompt_file"):
        raise HelperError("pending-prompt-missing")
    # Same normalization as the send (read_prompt drops one trailing newline),
    # so the stored prompt_sha256 is compared like for like.
    prompt = read_prompt(str(pending["prompt_file"]), False)
    prompt_sha = sha256_text(prompt)
    if prompt_sha != pending.get("prompt_sha256"):
        raise HelperError("pending-prompt-mismatch")
    url = str(pending.get("conversation_url") or "")
    expected = parse_chatgpt_url(url, {"conversation", "project-conversation"})
    # The pending record's tool policy governs the collect, exactly as at send.
    args.tool_confirmation = pending.get("tool_confirmation") or args.tool_confirmation
    args.expected_tool_label = pending.get("expected_tool_label") or args.expected_tool_label
    flow.tool_allowed_initial = bool(pending.get("tool_allowed_once_used"))
    browser.create_window(url, timeout=WINDOW_READY_TIMEOUT_CAP)
    mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
    snapshot = flow.wait_ready_for_shapes(min(args.timeout, WINDOW_READY_TIMEOUT_CAP), {expected["shape"]})
    identity = flow.verify_identity(snapshot)
    loaded = parse_chatgpt_url(snapshot["href"], {expected["shape"]})
    if loaded.get("conversation_id") != expected.get("conversation_id"):
        raise HelperError("stale-url", reason="collect-loaded-target-mismatch")
    flow.rendered_tracker = None
    if "body_text" in snapshot:
        flow.rendered_tracker = RenderedCompletionTracker(
            prompt, "", args.stable_seconds, expected.get("conversation_id"),
            baseline_count=pending.get("baseline_echo_count") or 0,
        )
    common = {
        "identity": identity,
        "url": sanitize_url(loaded),
        "pending_turn": {"sha256": sha256_text(Path(args.pending_file).read_text(encoding="utf-8")),
                         "sent_at": pending.get("sent_at"), "operation": pending.get("operation")},
    }
    try:
        try:
            final_snapshot, answer, selected_nodes, completion = flow.wait_completion(prompt_sha, pending.get("nonce"))
        finally:
            if getattr(flow, "tool_allowed_used", False) and not pending.get("tool_allowed_once_used"):
                # Persist the spent allow-once so no later collect of this turn clicks again.
                pending["tool_allowed_once_used"] = True
                write_private_text(Path(args.pending_file), json.dumps(pending, sort_keys=True))
    except HelperError as exc:
        if exc.code != "timeout":
            raise
        return {**common, "_terminal_state": "pending", "pending": {"answer_written": False, **exc.evidence}}
    final_parsed = parse_chatgpt_url(final_snapshot["href"], {"conversation", "project-conversation"})
    if final_parsed.get("conversation_id") != expected.get("conversation_id"):
        raise HelperError("stale-url", reason="collect-conversation-changed")
    response_receipt = write_response(Path(args.response_file), answer)
    return {
        **common,
        "messages": [message_receipt(node, pending.get("nonce")) for node in final_snapshot.get("messages", [])],
        "response": {
            **response_receipt,
            "assistant_node_count": len(selected_nodes),
            "assistant_turn": selected_nodes[-1].get("turn") if selected_nodes else None,
            "raw_response_in_receipt": False,
        },
        "completion": completion,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", required=True, choices=("ubuntu-primary", "mac"))
    parser.add_argument("--owner", required=True, help="Agent or operator name recorded in the mutex receipt")
    parser.add_argument("--mutex-mode", choices=("local", "external-ubuntu-held"), default="local", help=argparse.SUPPRESS)
    parser.add_argument("--external-lease-file", help=argparse.SUPPRESS)
    parser.add_argument("--external-previous-state-file", help=argparse.SUPPRESS)
    parser.add_argument("--profile-pin-file", default=str(default_pin_path()))
    parser.add_argument("--model-label", help="Exact visible composer model label; defaults to the profile pin")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--stable-seconds", type=float, default=DEFAULT_STABLE_SECONDS)
    parser.add_argument("--tool-confirmation", choices=("fail", "allow-once"), default="fail")
    parser.add_argument("--expected-tool-label", help="Exact connector/tool name required before an allow-once confirmation")
    parser.add_argument("--receipt-file")
    sub = parser.add_subparsers(dest="operation", required=True)

    sub.add_parser("status")
    sub.add_parser("inspect-model")

    preflight = sub.add_parser("preflight")
    add_prompt_args(preflight)
    preflight.add_argument("--private-diagnostic-file", required=True)
    preflight.add_argument("--private-prefill-diagnostic-file", required=True)
    preflight.add_argument("--owned-draft-proof-file", required=True)

    new = sub.add_parser("new")
    add_prompt_args(new)
    new.add_argument("--response-file", required=True)
    new.add_argument("--conversation-handoff-file", required=True)
    new.add_argument("--private-diagnostic-file")
    new.add_argument("--nonce")

    follow = sub.add_parser("follow-up")
    add_prompt_args(follow)
    source = follow.add_mutually_exclusive_group(required=True)
    source.add_argument("--conversation-url")
    source.add_argument("--conversation-url-file")
    follow.add_argument("--response-file", required=True)
    follow.add_argument("--private-diagnostic-file")
    follow.add_argument("--nonce")

    # vault-y0j4: send now, read later. ``--detach-after-send`` releases the
    # account lock as soon as the provider accepted the prompt; ``collect``
    # re-acquires it briefly to read the finished answer from the pending record.
    for detachable in (new, follow):
        detachable.add_argument("--detach-after-send", action="store_true",
                                help="return sent-pending once the prompt is accepted; collect the answer later")
        detachable.add_argument("--pending-file", help="private pending-turn record written on detach (required with --detach-after-send)")

    collect = sub.add_parser("collect")
    collect.add_argument("--pending-file", required=True)
    collect.add_argument("--response-file", required=True)
    collect.add_argument("--private-diagnostic-file")

    project = sub.add_parser("create-project")
    add_prompt_args(project)
    project.add_argument("--project-name", required=True)
    project.add_argument("--response-file", required=True)
    project.add_argument("--conversation-handoff-file", required=True)
    project.add_argument("--private-diagnostic-file")
    project.add_argument("--nonce")
    return parser


def add_prompt_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prompt-file")
    group.add_argument("--stdin", action="store_true")


def execute(args: argparse.Namespace) -> dict[str, Any]:
    started_at = utc_now()
    if args.mutex_mode == "external-ubuntu-held":
        mutex: MissionMutex | ExternalMutexLease = ExternalMutexLease(
            args.owner,
            args.route,
            args.operation,
            args.external_lease_file,
            args.external_previous_state_file,
        )
    else:
        mutex = MissionMutex(args.owner, args.route)
    browser: Browser | None = None
    cleanup: dict[str, Any] = {"complete": True, "state": "not-started", "window_id": None}
    base_receipt: dict[str, Any] = {
        "schema": SCHEMA,
        "operation": args.operation,
        "terminal_state": "started",
        "started_at": started_at,
        "route": {
            "selected": args.route,
            "fallback": "explicit-mac-only",
            "automatic_fallback": False,
        },
        "direct_chat_limit": direct_limit_posture(),
    }

    try:
        pin = load_json(Path(args.profile_pin_file))
        if args.route == "mac" and sys.platform == "darwin" and args.mutex_mode != "external-ubuntu-held":
            raise HelperError("mac-external-mutex-required")
        if args.route != "mac" and args.mutex_mode == "external-ubuntu-held":
            raise HelperError("external-mutex-route-invalid")
        detach = bool(getattr(args, "detach_after_send", False))
        if detach or args.operation == "collect":
            # The Mac broker holds the Ubuntu lock for its whole child process, so
            # send-now/read-later is an Ubuntu-primary capability only.
            if args.route != "ubuntu-primary" or args.mutex_mode != "local":
                raise HelperError("detach-route-unsupported", route=args.route)
            if detach and not getattr(args, "pending_file", None):
                raise HelperError("pending-file-required")
        mutex.acquire()
        browser = Browser(args.route)
        recovery = browser.recover_previous_cleanup(mutex.previous)
        base_receipt["route"]["browser_session_sha256"] = browser.start_session_sha256
        base_receipt["mutex"] = mutex.receipt()
        if recovery:
            base_receipt["mutex"]["previous_cleanup_recovery"] = recovery
        flow = ChatGPTFlow(browser, pin, args)

        if args.operation in {"status", "inspect-model"}:
            model_check: dict[str, Any] | None = None
            if args.operation == "status":
                snapshot, identity, model, model_check = flow.prepare_base(CHATGPT_ORIGIN + "/")
            else:
                # inspect-model is a direct read-only look at the account-default
                # model, which only renders in an existing-conversation composer.
                check_url = flow.model_check_conversation_url
                if check_url:
                    browser.create_window(str(check_url), timeout=WINDOW_READY_TIMEOUT_CAP)
                    snapshot = browser.wait_ready(min(args.timeout, WINDOW_READY_TIMEOUT_CAP))
                    identity = flow.verify_identity(snapshot)
                    snapshot, model = flow._visible_model_settled(snapshot)
                    model_check = {
                        "scope": "existing-conversation-view",
                        "url": sanitize_url(parse_chatgpt_url(snapshot["href"], {"conversation", "project-conversation"})),
                        "identity_matched": identity["matched"],
                        "expected_visible_label": flow.expected_model,
                        "visible_label": model,
                        "matches_expected": model == flow.expected_model,
                    "current_selection": getattr(flow, "current_model_evidence", None),
                        "composer_pill": {"label": model, "kind": "model"},
                    }
                else:
                    browser.create_window(CHATGPT_ORIGIN + "/", timeout=WINDOW_READY_TIMEOUT_CAP)
                    snapshot = browser.wait_ready(min(args.timeout, WINDOW_READY_TIMEOUT_CAP))
                    identity = flow.verify_identity(snapshot)
                    model = flow.visible_model(snapshot)
            mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
            parsed = parse_chatgpt_url(snapshot["href"], {"root", "conversation", "project-root", "project-conversation"})
            result = {
                "identity": identity,
                "model": {
                    "expected_visible_label": flow.expected_model,
                    "visible_label": model,
                    "matches_expected": model == flow.expected_model,
                    "current_selection": getattr(flow, "current_model_evidence", None),
                    "rendered_slugs": [],
                    "claim_scope": "existing-conversation-view" if model_check else "visible-ui-evidence-only",
                },
                "url": sanitize_url(parsed),
                "auth": "authenticated-pinned-profile",
            }
            if model_check:
                result["model_check"] = model_check
        elif args.operation == "collect":
            result = collect_pending(flow, browser, mutex, args, base_receipt)
            if result.get("_terminal_state") == "pending":
                result.pop("_terminal_state")
                base_receipt.update(result)
                base_receipt["terminal_state"] = "pending"
                return base_receipt
        else:
            prompt = read_prompt(args.prompt_file, args.stdin)
            prompt_sha = sha256_text(prompt)
            if args.operation == "preflight":
                start_snapshot, identity, model, model_check = flow.prepare_base(CHATGPT_ORIGIN + "/")
                mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
                parse_chatgpt_url(start_snapshot["href"], {"root"})
                if normalize_visible(start_snapshot.get("composer_aria")) not in {"Chat with ChatGPT", "Ask ChatGPT"} or start_snapshot.get("messages"):
                    raise HelperError(
                        "stale-url",
                        reason="preflight-root-not-empty",
                        composer_aria_sha256=hash_or_none(normalize_visible(start_snapshot.get("composer_aria"))),
                        observed_message_count=len(start_snapshot.get("messages", [])),
                    )
                preflight_result = flow.run_preflight(prompt)
                result = {
                    "identity": identity,
                    "model": {
                        "expected_visible_label": flow.expected_model,
                        "visible_label": model,
                        "matches_expected": model == flow.expected_model,
                        "current_selection": getattr(flow, "current_model_evidence", None),
                        "rendered_slugs": [],
                        "claim_scope": "existing-conversation-view" if model_check else "visible-ui-evidence-only",
                    },
                    "auth": "authenticated-pinned-profile",
                    **({"model_check": model_check} if model_check else {}),
                    **preflight_result,
                }
                base_receipt.update(result)
                base_receipt["terminal_state"] = "completed"
                return base_receipt
            if args.operation == "new":
                start_snapshot, identity, model, model_check = flow.prepare_base(CHATGPT_ORIGIN + "/")
                mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
                start_parsed = parse_chatgpt_url(start_snapshot["href"], {"root"})
                if normalize_visible(start_snapshot.get("composer_aria")) not in {"Chat with ChatGPT", "Ask ChatGPT"} or start_snapshot.get("messages"):
                    raise HelperError(
                        "stale-url",
                        reason="new-chat-root-not-empty",
                        composer_aria_sha256=hash_or_none(normalize_visible(start_snapshot.get("composer_aria"))),
                        observed_message_count=len(start_snapshot.get("messages", [])),
                    )
                project_name_hash = None
                expected_project = None
                expected_project_route = None
                expected_conversation = None
                send_page_shape = "root"
                project_pill: dict[str, Any] | None = None
            elif args.operation == "follow-up":
                target_url = read_conversation_url(args)
                expected = parse_chatgpt_url(target_url, {"conversation", "project-conversation"})
                start_snapshot, identity, model, model_check = flow.prepare_base(target_url)
                mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
                start_parsed = parse_chatgpt_url(start_snapshot["href"], {expected["shape"]})
                if (
                    start_parsed.get("conversation_id") != expected.get("conversation_id")
                    or start_parsed.get("project_id") != expected.get("project_id")
                    or start_parsed.get("project_route_segment") != expected.get("project_route_segment")
                ):
                    raise HelperError("stale-url", reason="loaded-target-mismatch")
                rendered_body = str(start_snapshot.get("body_text") or "")
                rendered_exchange = "You said:" in rendered_body and "ChatGPT said:" in rendered_body
                if not start_snapshot.get("messages") and not rendered_exchange:
                    raise HelperError("stale-url", reason="follow-up-conversation-empty")
                expected_project = expected.get("project_id")
                expected_project_route = expected.get("project_route_segment")
                expected_conversation = expected.get("conversation_id")
                project_name_hash = None
                send_page_shape = expected["shape"]
                project_pill = None
            elif args.operation == "create-project":
                project_slug = normalized_project_slug(args.project_name)
                if not project_slug:
                    raise HelperError("project-name-invalid")
                start_snapshot, identity, model, model_check = flow.prepare_base(CHATGPT_ORIGIN + "/")
                mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
                parse_chatgpt_url(start_snapshot["href"], {"root"})
                if normalize_visible(start_snapshot.get("composer_aria")) not in {"Chat with ChatGPT", "Ask ChatGPT"} or start_snapshot.get("messages"):
                    raise HelperError("stale-url", reason="project-creation-root-not-empty")
                start_snapshot, project_parsed = flow.create_project(args.project_name)
                start_snapshot, project_pill_label, project_pill_kind = flow.ensure_pill_for_page("project-root", start_snapshot)
                project_pill = {"label": project_pill_label, "kind": project_pill_kind}
                start_parsed = project_parsed
                expected_project = project_parsed.get("project_id")
                expected_project_route = project_parsed.get("project_route_segment")
                expected_conversation = None
                project_name_hash = sha256_text(normalize_visible(args.project_name))
                send_page_shape = "project-root"
            else:
                raise HelperError("operation-invalid")

            prompt_receipt = flow.fill_prompt(prompt)
            prompt_receipt["send_ready"] = flow.wait_send_ready(prompt, page_shape=send_page_shape)
            flow.send_prompt()
            if getattr(args, "detach_after_send", False):
                result = detach_after_send(
                    flow, args, prompt_sha,
                    start_parsed=start_parsed,
                    expected_conversation=expected_conversation,
                    expected_project=expected_project,
                    expected_project_route=expected_project_route,
                    identity=identity, model=model, model_check=model_check,
                    prompt_receipt=prompt_receipt,
                )
                base_receipt.update(result)
                base_receipt["terminal_state"] = "sent-pending"
                return base_receipt
            final_snapshot, answer, selected_nodes, completion = flow.wait_completion(prompt_sha, args.nonce)
            final_parsed = parse_chatgpt_url(
                final_snapshot["href"],
                {"conversation", "project-conversation"},
            )
            if args.operation == "new" and final_parsed.get("conversation_id") == start_parsed.get("conversation_id"):
                raise HelperError("stale-url", reason="new-chat-did-not-create-conversation")
            if args.operation == "follow-up":
                if final_parsed.get("conversation_id") != expected_conversation:
                    raise HelperError("stale-url", reason="follow-up-conversation-changed")
                if final_parsed.get("project_id") != expected_project:
                    raise HelperError("project-mismatch", reason="follow-up-project-changed")
                if final_parsed.get("project_route_segment") != expected_project_route:
                    raise HelperError("project-mismatch", reason="follow-up-project-route-changed")
            if args.operation == "create-project":
                if final_parsed.get("project_id") != expected_project:
                    raise HelperError("project-mismatch", reason="project-route-changed")
                expected_segment = f"{expected_project}-{normalized_project_slug(args.project_name)}"
                if final_parsed.get("project_route_segment") != expected_segment:
                    raise HelperError(
                        "project-mismatch",
                        reason="project-name-route-suffix-mismatch",
                        expected_route_sha256=sha256_text(expected_segment),
                        observed_route_sha256=hash_or_none(final_parsed.get("project_route_segment")),
                    )

            rendered_model = rendered_slug_receipt(selected_nodes, flow.allowed_slugs)
            # Optional rendered slugs are evidence, not a second model-version gate.
            response_receipt = write_response(Path(args.response_file), answer)
            handoff_receipt = None
            if args.operation in {"new", "create-project"}:
                final_url_parts = urlsplit(final_snapshot["href"])
                canonical_url = urlunsplit((final_url_parts.scheme, final_url_parts.netloc, final_url_parts.path, "", ""))
                handoff_receipt = write_private_text(Path(args.conversation_handoff_file), canonical_url)
            all_nodes = final_snapshot.get("messages", [])
            model_block = {
                "expected_visible_label": flow.expected_model,
                "visible_label": model,
                "matches_expected": model == flow.expected_model,
                "current_selection": getattr(flow, "current_model_evidence", None),
                **rendered_model,
            }
            if project_pill:
                model_block["project_composer_pill"] = project_pill
            result = {
                "identity": identity,
                "model": model_block,
                "url": sanitize_url(final_parsed),
                "project_name_sha256": project_name_hash,
                "conversation_handoff": handoff_receipt,
                "prompt": prompt_receipt,
                "messages": [message_receipt(node, args.nonce) for node in all_nodes],
                "response": {
                    **response_receipt,
                    "assistant_node_count": len(selected_nodes),
                    "assistant_turn": selected_nodes[-1].get("turn") if selected_nodes else None,
                    "raw_response_in_receipt": False,
                },
                "completion": completion,
            }
            if model_check:
                result["model_check"] = model_check

        base_receipt.update(result)
        base_receipt["terminal_state"] = "completed"
        return base_receipt
    except HelperError as exc:
        base_receipt["terminal_state"] = exc.code
        base_receipt["error"] = {"code": exc.code, "evidence": exc.evidence}
        return base_receipt
    except Exception as exc:
        base_receipt["terminal_state"] = "unexpected-runtime-error"
        base_receipt["error"] = {
            "code": "unexpected-runtime-error",
            "evidence": {"error_type": type(exc).__name__},
        }
        return base_receipt
    finally:
        if browser is not None:
            try:
                cleanup = browser.close_window()
            except Exception as exc:
                cleanup = {
                    "complete": False,
                    "state": "cleanup-failure",
                    "window_id": browser.window_id,
                    "browser_session_sha256": browser.start_session_sha256,
                    "error_type": type(exc).__name__,
                }
            browser.disconnect()
        if mutex.handle is not None:
            mutex.release(cleanup)
        base_receipt["cleanup"] = cleanup
        base_receipt["mutex"] = mutex.receipt()
        base_receipt["ended_at"] = utc_now()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.timeout <= 0 or args.stable_seconds <= 0:
        parser.error("--timeout and --stable-seconds must be positive")

    interrupted: dict[str, int | None] = {"signal": None}

    def signal_handler(signum: int, _frame: Any) -> None:
        interrupted["signal"] = signum
        raise Interrupted(signum)

    old_handlers = {sig: signal.signal(sig, signal_handler) for sig in (signal.SIGINT, signal.SIGTERM)}
    receipt: dict[str, Any]
    try:
        receipt = execute(args)
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)

    terminal_state = receipt.get("terminal_state")
    exit_code = {"completed": 0, "sent-pending": 0, "mutex-busy": 75, "pending": 76}.get(str(terminal_state), 2)

    receipt = enforce_receipt_redaction(receipt, args.operation)
    if receipt.get("terminal_state") == "receipt-redaction-failure":
        exit_code = 3

    rendered = json.dumps(receipt, indent=2, sort_keys=True)
    if args.receipt_file:
        path = Path(args.receipt_file).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
