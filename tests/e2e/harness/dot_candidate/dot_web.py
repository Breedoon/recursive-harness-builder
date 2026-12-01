#!/usr/bin/env python3
"""Owned-window Dot control over the authenticated Ubuntu Firefox route."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from chatgpt_web import (
    Browser, ChatGPTFlow, HelperError, Interrupted, MissionMutex, SIDEBAR_OPEN_ATTEMPTS,
    SIDEBAR_OPEN_RETRY_SECONDS, default_pin_path,
    load_json, read_prompt, sha256_text, utc_now,
    write_private_text, write_response,
)

DOT_HOME = "https://chatgpt.com/dots/home"
# vault-y0j4: Dot has one composer, so a detached Dot turn leaves a private marker
# until it is collected; every Dot send refuses while one is outstanding.
DOT_PENDING = Path("/workspace/runtime/state/chatgpt-web/dot-pending.json")
PENDING_SCHEMA = "dot-web.pending-turn.v1"
_DOT_CHANNEL_KEY = json.dumps({"provider": "dot", "external_id": "singleton"}, sort_keys=True, separators=(",", ":"))
DOT_CHANNEL_LOCK = DOT_PENDING.parent.parent / "external-agent-channels" / (sha256_text(_DOT_CHANNEL_KEY) + ".lock")


class DotChannel:
    def __init__(self, path: Path, inherited_fd: int | None = None):
        self.path = path
        self.inherited_fd = inherited_fd
        self.fd = None

    def acquire(self) -> None:
        if self.inherited_fd is not None:
            try:
                actual = os.fstat(self.inherited_fd)
                expected = self.path.stat()
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise HelperError("dot-channel-lease-invalid")
                fcntl.flock(self.inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise HelperError("dot-channel-lease-invalid") from exc
            self.fd = self.inherited_fd
            return
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self.fd)
            self.fd = None
            raise HelperError("dot-channel-busy") from exc

    def release(self) -> None:
        if self.fd is not None and self.inherited_fd is None:
            os.close(self.fd)
        self.fd = None


def load_pending(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema": "unreadable"}
    return value if isinstance(value, dict) else {"schema": "unreadable"}


def pending_sha(path: Path) -> str:
    return sha256_text(path.read_text(encoding="utf-8"))


def pending_progress(snapshot: dict, prompt: str, nonce: str | None, baseline_ids: set[str]) -> dict | None:
    messages = snapshot.get("messages", [])
    own = [m for m in messages if m["role"] == "user" and m["text"] == prompt and m["id"] not in baseline_ids]
    if len(own) != 1:
        return None
    owner = own[0]
    later_user_orders = [m["order"] for m in messages if m["role"] == "user" and m["order"] > owner["order"]
                         and m["id"] not in baseline_ids]
    if later_user_orders:
        return None
    replies = [m for m in messages if m["role"] == "assistant" and m["order"] > owner["order"]
               and m["id"] not in baseline_ids and m["text"].strip()]
    return {
        "schema": "dot-web.progress/1", "nonterminal": True,
        "correlation": "assistant-messages-after-exact-pending-owner-prompt",
        "prompt_sha256": sha256_text(prompt), "nonce": nonce,
        "dot_thread_sha256": snapshot.get("dot_thread_sha256"),
        "owner_message_sha256": sha256_text(owner["id"]),
        "replies": [{"message_sha256": sha256_text(m["id"]), "text": m["text"]} for m in replies],
        "classification_required": True,
    }


def parse_dot_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise HelperError("dot-url-invalid") from None
    # Since 2026-10-29 the authenticated Dot home redirects /dots/home to
    # /dots/<uuid>~<32 hex>; the tilde suffix is the live thread URL shape
    # (obs-72.2, bead vault-8as4). Only exactly 32 hex chars may follow the uuid.
    if (parsed.scheme != "https" or parsed.hostname != "chatgpt.com"
            or parsed.username or parsed.password or port not in (None, 443)
            or not re.fullmatch(r"/dots/(?:home|[0-9a-fA-F-]{36}(?:~[0-9a-fA-F]{32})?)/?", parsed.path)):
        raise HelperError("dot-url-invalid")
    return parsed.path.rstrip("/")


class DotBrowser(Browser):
    def dot_snapshot(self) -> dict:
        snapshot = self.page_snapshot()
        if snapshot.get("login_visible") and not snapshot.get("profile_control_count"):
            raise HelperError("auth-unavailable")
        parse_dot_url(snapshot["href"])
        dot = self.eval_content(r"""
        (() => {
          const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
          const norm = s => (s || '').normalize('NFKC').replace(/\s+/g, ' ').trim();
          const records = [...document.querySelectorAll('article.message-row[data-message-id]')].map((e, order) => ({
            id: e.getAttribute('data-message-id'), order,
            role: e.classList.contains('self') ? 'user' : 'assistant',
            text: (e.querySelector('.message-text') || e.querySelector('.message-body') || e).innerText || ''
          }));
          const approvalLabels = new Set(['Allow', 'Allow once', 'Approve', 'Confirm']);
          const surfaces = [...document.querySelectorAll('[role="dialog"],article.message-row[data-message-id]')]
            .filter(visible).map(e => ({element:e, buttons:[...e.querySelectorAll('button')]
              .filter(b => visible(b) && !b.disabled && approvalLabels.has(norm(b.innerText || b.getAttribute('aria-label'))))}))
            .filter(s => s.buttons.length);
          const approvals = surfaces.map((s, index) => ({
            index, context: s.element.innerText || '',
            labels: s.buttons.map(b => norm(b.innerText || b.getAttribute('aria-label'))),
            message_id: s.element.getAttribute('data-message-id') || null
          }));
          const transient = [...document.querySelectorAll('div,span,p')].filter(e => visible(e) && !e.childElementCount)
            .map(e => norm(e.innerText));
          const profileButtons = [...document.querySelectorAll('button')].filter(e =>
            ['Open your dot’s profile', 'Close your dot’s profile'].includes(e.getAttribute('aria-label')));
          return JSON.stringify({messages:records, approvals,
            reconnecting:transient.some(s => /^Reconnecting(?:…|\.{3})?$/.test(s)),
            paused:transient.some(s => /^Your dot was paused out of precaution$/.test(s)),
            dot_profile_present:profileButtons.some(visible),
            dot_profile_control_count:profileButtons.length
          });
        })()
        """)
        # A narrow responsive surface can hide the exact profile control even
        # with a mounted and loaded Dot thread. Only passive status can use it.
        if not isinstance(dot, dict) or not (dot.get("dot_profile_present") or (
            getattr(self, "passive_status", False) and dot.get("dot_profile_control_count") == 1 and dot.get("messages")
        )):
            raise HelperError("dot-ui-unavailable")
        snapshot.update(dot)
        threads = {str(m["id"]).split("~")[1] for m in snapshot["messages"] if len(str(m["id"]).split("~")) >= 2}
        if len(threads) > 1:
            raise HelperError("dot-thread-ambiguous")
        snapshot["dot_thread_sha256"] = sha256_text(next(iter(threads))) if threads else None
        return snapshot

    def click_approval(self, index: int, label: str, expected_context: str) -> None:
        selector = self.mark_element(
            f"""(() => {{
              const visible = e => !!(e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
              const norm = s => (s || '').normalize('NFKC').replace(/\\s+/g, ' ').trim();
              const labels = new Set(['Allow', 'Allow once', 'Approve', 'Confirm']);
              const surfaces = [...document.querySelectorAll('[role=dialog],article.message-row[data-message-id]')]
                .filter(visible).map(e => ({{element:e, buttons:[...e.querySelectorAll('button')].filter(b => visible(b) && !b.disabled && labels.has(norm(b.innerText || b.getAttribute('aria-label'))))}}))
                .filter(surface => surface.buttons.length);
              const surface = surfaces[{index}];
              if (!surface || surface.element.innerText !== {json.dumps(expected_context)}) return null;
              const buttons = surface.buttons.filter(b => norm(b.innerText || b.getAttribute('aria-label')) === {json.dumps(label)});
              return buttons.length === 1 ? buttons[0] : null;
            }})()""",
            self.run_token + "-approval",
        )
        self.trusted_click(selector)


class DotFlow:
    def __init__(self, browser: DotBrowser, pin: dict, args: argparse.Namespace):
        self.browser = browser
        self.args = args
        self.base = ChatGPTFlow(browser, pin, args)
        self.thread = None
        self.send_attempted = False
        self.send_confirmed = False
        self.owned_prompt = None
        self.last_response_snapshot = None

    def snapshot(self) -> dict:
        self.browser.assert_session_unchanged()
        snapshot = self.browser.dot_snapshot()
        thread = snapshot.get("dot_thread_sha256")
        if self.thread and thread and thread != self.thread:
            raise HelperError("dot-thread-changed")
        if not self.thread and thread:
            self.thread = thread
        return snapshot

    def prepare(self, url: str, mutex: MissionMutex | None = None) -> tuple[dict, dict]:
        parse_dot_url(url)
        self.browser.create_window(url)
        if mutex:
            mutex.write_state("active", window_id=self.browser.window_id, browser_session_sha256=self.browser.start_session_sha256)
        deadline = time.monotonic() + min(self.args.timeout, 40)
        identity = None
        sidebar_attempts, sidebar_last = 0, None
        while True:
            if identity is None:
                page = self.browser.page_snapshot()
                if page.get("login_visible") and not page.get("profile_control_count"):
                    raise HelperError("auth-unavailable")
                if not page.get("profile_control_count"):
                    if (page.get("sidebar_toggle_count") and hasattr(self.browser, "open_sidebar")
                            and sidebar_attempts < SIDEBAR_OPEN_ATTEMPTS
                            and (sidebar_last is None or time.monotonic() - sidebar_last >= SIDEBAR_OPEN_RETRY_SECONDS)):
                        # The profile control lives in the sidebar, which a fresh (narrow) window starts without.
                        sidebar_attempts += 1
                        sidebar_last = time.monotonic()
                        self.browser.open_sidebar()
                        time.sleep(0.5)
                        continue
                    if time.monotonic() >= deadline:
                        raise HelperError("route-unavailable", route=self.browser.route, reason="account-ui-not-ready")
                    time.sleep(0.5)
                    continue
                parse_dot_url(page["href"])
                try:
                    identity = self.base.verify_identity(page)
                except HelperError as exc:
                    empty_plan = (exc.code == "account-mismatch" and exc.evidence.get("reason") == "plan-label-mismatch"
                                  and exc.evidence.get("observed_plan_sha256") == [])
                    missing_header = (exc.code == "auth-unavailable" and exc.evidence.get("reason") in {
                        "profile-menu-identity-not-exposed", "profile-identity-not-exposed"})
                    if not (empty_plan or missing_header) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.5)
                    continue
            try:
                snapshot = self.snapshot()
            except HelperError as exc:
                if exc.code not in {"dot-url-invalid", "dot-ui-unavailable"}:
                    raise
                if time.monotonic() >= deadline:
                    raise HelperError("route-unavailable", route=self.browser.route) from exc
                time.sleep(0.5)
                continue
            if not snapshot.get("reconnecting"):
                waiting_for_history = self.args.operation in {"read", "collect"} or (
                    self.args.operation == "status" and not (snapshot.get("composer_present") and snapshot.get("composer_editable")))
                if waiting_for_history and not snapshot.get("messages"):
                    if time.monotonic() >= deadline:
                        raise HelperError("route-unavailable", route=self.browser.route, reason="dot-history-not-ready")
                    time.sleep(0.5)
                    continue
                if self.args.operation == "send":
                    self.browser.wait_ready(min(self.args.timeout, 40))
                    snapshot = self.snapshot()
                return snapshot, identity
            if time.monotonic() >= deadline:
                raise HelperError("dot-reconnecting")
            time.sleep(0.5)

    def fill_and_send(self, prompt: str) -> dict:
        snapshot = self.snapshot()
        if snapshot.get("composer_text"):
            raise HelperError("unknown-draft-present", length=len(snapshot["composer_text"]), sha256=sha256_text(snapshot["composer_text"]))
        if snapshot.get("paused"):
            raise HelperError("dot-paused")
        readback = self.base._fill_prompt_dom(prompt)
        self.owned_prompt = prompt
        deadline = time.monotonic() + min(self.args.timeout, 15)
        while True:
            snapshot = self.snapshot()
            if snapshot.get("composer_text") != prompt:
                raise HelperError("prompt-readback-mismatch")
            if snapshot.get("send_present") and snapshot.get("send_disabled") is False and not snapshot.get("reconnecting"):
                break
            if time.monotonic() >= deadline:
                raise HelperError("send-not-ready")
            time.sleep(0.3)
        if getattr(self.args, "interaction_delay", 0):
            time.sleep(self.args.interaction_delay)
            snapshot = self.snapshot()
            if snapshot.get("composer_text") != prompt or not snapshot.get("send_present") or snapshot.get("send_disabled") is not False:
                raise HelperError("send-not-ready")
        self.send_attempted = True
        self.base.send_prompt()
        self.send_confirmed = True
        return readback

    def cleanup_unsent_draft(self) -> dict:
        if not self.owned_prompt or self.send_attempted:
            return {"action": "none"}
        snapshot = self.snapshot()
        if snapshot.get("composer_text") != self.owned_prompt:
            return {"action": "not-cleared", "reason": "draft-no-longer-matches-owned-prompt"}
        cleared = self.browser.eval_content(f"""
        (() => {{
          const editors = [...document.querySelectorAll('[contenteditable=true]')].filter(e => e.isContentEditable && e.getClientRects().length);
          if (editors.length !== 1) return false;
          const editor = editors[0];
          const read = n => n.nodeType === 3 ? n.nodeValue : n.nodeName === 'BR' ? '\\n' : [...(n.childNodes || [])].map(read).join('');
          if (read(editor) !== {json.dumps(self.owned_prompt)}) return false;
          editor.focus();
          const range = document.createRange(); range.selectNodeContents(editor);
          const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
          document.execCommand('delete', false, null);
          return true;
        }})()
        """)
        if cleared is not True or self.snapshot().get("composer_text") != "":
            raise HelperError("owned-draft-clear-unverified")
        return {"action": "cleared-exact-owned-unsent-draft", "exact_match": True}

    def wait_send_accepted(self, prompt: str, baseline_ids: set[str], timeout: float = 60) -> dict:
        deadline = time.monotonic() + min(self.args.timeout, timeout)
        while time.monotonic() < deadline:
            snapshot = self.snapshot()
            own = [m for m in snapshot.get("messages", []) if m["role"] == "user" and m["text"] == prompt and m["id"] not in baseline_ids]
            if len(own) > 1:
                raise HelperError("dot-owner-ambiguous", send_may_have_completed=True)
            if own:
                return {"accepted": True, "prompt_message_sha256": sha256_text(own[0]["id"]),
                        "evidence": "new-owner-message-rendered"}
            time.sleep(0.5)
        raise HelperError("detach-send-unconfirmed", send_may_have_completed=True)

    def wait_response(self, prompt: str, nonce: str | None, baseline_ids: set[str]) -> tuple[dict, str, dict]:
        deadline = time.monotonic() + self.args.timeout
        stable_key = None
        stable_since = None
        while time.monotonic() < deadline:
            snapshot = self.snapshot()
            self.last_response_snapshot = snapshot
            messages = snapshot.get("messages", [])
            own = [m for m in messages if m["role"] == "user" and m["text"] == prompt and m["id"] not in baseline_ids]
            if len(own) > 1:
                raise HelperError("dot-owner-ambiguous", send_may_have_completed=True)
            if own:
                owner = own[0]
                later_user = [m for m in messages if m["role"] == "user" and m["order"] > owner["order"] and m["id"] not in baseline_ids]
                if later_user:
                    raise HelperError("dot-turn-intervened", send_may_have_completed=True)
                answers = [m for m in messages if m["role"] == "assistant" and m["order"] > owner["order"] and m["id"] not in baseline_ids and m["text"].strip()]
                if nonce:
                    answers = [m for m in answers if nonce in m["text"]]
                    if len(answers) > 1:
                        raise HelperError("dot-response-ambiguous", send_may_have_completed=True)
                if answers and not snapshot.get("reconnecting") and not snapshot.get("stop_present") and not snapshot.get("approvals"):
                    answer = answers[-1]
                    key = (owner["id"], answer["id"], sha256_text(answer["text"]))
                    if key != stable_key:
                        stable_key, stable_since = key, time.monotonic()
                    elif time.monotonic() - stable_since >= self.args.stable_seconds:
                        return snapshot, answer["text"], {
                            "prompt_message_sha256": sha256_text(owner["id"]),
                            "response_message_sha256": sha256_text(answer["id"]),
                            "stable_seconds": self.args.stable_seconds,
                            "nonce_matched": bool(nonce and nonce in answer["text"]),
                            "extraction": "new-dot-assistant-after-exact-new-owner-message",
                        }
                else:
                    stable_key, stable_since = None, None
            if snapshot.get("approvals"):
                if self.args.approval_context_file:
                    write_private_text(Path(self.args.approval_context_file), json.dumps(snapshot["approvals"], ensure_ascii=False, indent=2))
                raise HelperError("dot-approval-required", approval_context_sha256=[sha256_text(a["context"]) for a in snapshot["approvals"]])
            if snapshot.get("paused"):
                raise HelperError("dot-paused")
            time.sleep(getattr(self.args, "poll_seconds", 0.5))
        raise HelperError("timeout", send_may_have_completed=True)


def status_projection(snapshot: dict) -> dict:
    return {
        "dot_path": parse_dot_url(snapshot["href"]),
        "dot_thread_sha256": snapshot.get("dot_thread_sha256"),
        "composer_present": bool(snapshot.get("composer_present")),
        "draft_length": len(snapshot.get("composer_text", "")),
        "draft_sha256": sha256_text(snapshot.get("composer_text", "")),
        "reconnecting": bool(snapshot.get("reconnecting")),
        "paused": bool(snapshot.get("paused")),
        "message_count": len(snapshot.get("messages", [])),
        "approvals": [{"context_sha256": sha256_text(a["context"]), "labels": a["labels"]} for a in snapshot.get("approvals", [])],
        "raw_messages_retained": False,
        "dot_model_attested": False,
    }


def approve_once(flow: DotFlow, snapshot: dict, expected: str, label: str) -> dict:
    matches = [a for a in snapshot.get("approvals", []) if sha256_text(a["context"]) == expected and label in a["labels"]]
    if len(matches) != 1:
        raise HelperError("approval-context-mismatch", matching_count=len(matches))
    fresh = flow.snapshot()
    matches = [a for a in fresh.get("approvals", []) if sha256_text(a["context"]) == expected and label in a["labels"]]
    if len(matches) != 1:
        raise HelperError("approval-context-changed")
    flow.browser.click_approval(matches[0]["index"], label, matches[0]["context"])
    deadline = time.monotonic() + min(flow.args.timeout, 15)
    while time.monotonic() < deadline:
        after = flow.snapshot()
        if all(sha256_text(a["context"]) != expected for a in after.get("approvals", [])):
            return {"action": "normal-approval-clicked", "expected_context_sha256": expected, "label": label, "control_disappeared": True, "provider_decision_attested": False}
        time.sleep(0.3)
    raise HelperError("approval-result-unverified", click_may_have_completed=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--url", default=DOT_HOME)
    parser.add_argument("--pin-file", default=str(default_pin_path()))
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--stable-seconds", type=float, default=2)
    parser.add_argument("--poll-seconds", type=float, default=0.5)
    parser.add_argument("--interaction-delay", type=float, default=0)
    parser.add_argument("--channel-lock-fd", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--channel-lock-path", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--receipt-file")
    parser.add_argument("--approval-context-file", help="Private normal approval text for agent scope review")
    parser.add_argument("--model-label", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--pending-file", default=str(DOT_PENDING), help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("status")
    send = sub.add_parser("send")
    group = send.add_mutually_exclusive_group(required=True)
    group.add_argument("--prompt-file")
    group.add_argument("--stdin", action="store_true")
    send.add_argument("--response-file", required=True)
    send.add_argument("--nonce")
    send.add_argument("--detach", action="store_true", help="return sent-pending once Dot shows the message; collect later")
    collect = sub.add_parser("collect")
    collect.add_argument("--response-file", required=True)
    collect.add_argument("--expected-pending-sha256", help="collect only this exact pending turn")
    collect.add_argument("--retain-pending", action="store_true", help="leave the exact turn marker for downstream durable acknowledgement")
    clear = sub.add_parser("clear-pending")
    clear.add_argument("--expected-pending-sha256", required=True,
                       help="sha256 of the pending marker, from a prior receipt; clears only that exact marker")
    read = sub.add_parser("read")
    read.add_argument("--response-file", required=True)
    read.add_argument("--nonce", help="Select latest visible Dot response containing this marker")
    approve = sub.add_parser("approve")
    approve.add_argument("--expected-context-sha256", required=True)
    approve.add_argument("--label", choices=["Allow", "Allow once", "Approve", "Confirm"], required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.timeout <= 0 or args.stable_seconds < 1 or args.poll_seconds <= 0 or args.interaction_delay < 0:
        raise SystemExit("timeout and poll-seconds must be positive, stable-seconds at least one, and interaction-delay nonnegative")
    parse_dot_url(args.url)
    if (args.channel_lock_fd is None) != (args.channel_lock_path is None):
        raise SystemExit("channel lock fd and path must be provided together")
    pin = load_json(Path(args.pin_file))
    mutex = MissionMutex(args.owner, "ubuntu-primary")
    channel = DotChannel(Path(args.channel_lock_path) if args.channel_lock_path else DOT_CHANNEL_LOCK, args.channel_lock_fd)
    channel_acquired = False
    browser = None
    flow = None
    def interrupted(signum, _frame):
        raise Interrupted(signum)
    old_handlers = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGINT, signal.SIGTERM)}
    cleanup = {"complete": True, "state": "no-window-created"}
    acquired = False
    intent_sha = None
    clear_on_success = False
    receipt = {"schema": "dot-web/1", "at": utc_now(), "operation": args.operation, "route": "ubuntu-primary", "send_called": False}
    code = 1
    try:
        if args.operation in {"send", "collect", "clear-pending", "approve"}:
            channel.acquire(); channel_acquired = True
        mutex.acquire(); acquired = True
        browser = DotBrowser("ubuntu-primary")
        browser.passive_status = args.operation == "status"
        recovery = browser.recover_previous_cleanup(mutex.previous)
        if recovery:
            receipt["prior_cleanup"] = recovery
        flow = DotFlow(browser, pin, args)
        snapshot, identity = flow.prepare(args.url, mutex)
        mutex.write_state("active", window_id=browser.window_id, browser_session_sha256=browser.start_session_sha256)
        receipt.update(identity=identity, status=status_projection(snapshot))
        if args.approval_context_file:
            write_private_text(Path(args.approval_context_file), json.dumps(snapshot.get("approvals", []), ensure_ascii=False, indent=2))
        pending_path = Path(args.pending_file)
        outstanding = load_pending(pending_path)
        if outstanding is not None:
            receipt["pending_turn"] = {"sha256": pending_sha(pending_path), "sent_at": outstanding.get("sent_at"),
                                       "owner": outstanding.get("owner")}
        if args.operation == "send":
            if outstanding is not None:
                # One Dot composer: a detached turn must be collected (or its exact
                # marker cleared after reconciliation) before anyone sends again.
                raise HelperError("dot-turn-pending", pending_sha256=receipt["pending_turn"]["sha256"])
            prompt = read_prompt(args.prompt_file, args.stdin)
            baseline = {m["id"] for m in snapshot["messages"]}
            marker = {"schema": PENDING_SCHEMA, "owner": args.owner, "prompt": prompt,
                      "prompt_sha256": sha256_text(prompt), "nonce": args.nonce,
                      "baseline_ids": sorted(baseline), "sent_at": utc_now(),
                      "dot_thread_sha256": snapshot.get("dot_thread_sha256"), "phase": "send-intent"}
            pending_path.parent.mkdir(parents=True, exist_ok=True)
            receipt["pending_written"] = write_private_text(pending_path, json.dumps(marker, ensure_ascii=False, sort_keys=True))
            intent_sha = pending_sha(pending_path)
            receipt["pending_turn"] = {"sha256": intent_sha, "sent_at": marker["sent_at"], "owner": args.owner}
            receipt["prompt"] = flow.fill_and_send(prompt)
            receipt["send_called"] = True
            if args.detach:
                acceptance = flow.wait_send_accepted(prompt, baseline)
                owner_hash = acceptance.get("prompt_message_sha256")
                if not isinstance(owner_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", owner_hash):
                    raise HelperError("dot-owner-unconfirmed", send_may_have_completed=True)
                marker["phase"] = "sent-confirmed"
                marker["owner_message_sha256"] = owner_hash
                receipt["pending_written"] = write_private_text(pending_path, json.dumps(marker, ensure_ascii=False, sort_keys=True))
                intent_sha = pending_sha(pending_path)
                receipt["pending_turn"]["sha256"] = intent_sha
                receipt["send_acceptance"] = acceptance
                receipt["lock_released_before_answer"] = True
                receipt["result"] = "sent-pending"; code = 0
            else:
                _, response, completion = flow.wait_response(prompt, args.nonce, baseline)
                receipt["response"] = write_response(Path(args.response_file), response)
                receipt["completion"] = completion
                clear_on_success = True
        elif args.operation == "collect":
            if outstanding is None or outstanding.get("schema") != PENDING_SCHEMA:
                raise HelperError("dot-pending-missing" if outstanding is None else "dot-pending-invalid")
            if args.expected_pending_sha256 and receipt["pending_turn"]["sha256"] != args.expected_pending_sha256:
                raise HelperError("pending-sha256-mismatch")
            if outstanding.get("dot_thread_sha256") and outstanding["dot_thread_sha256"] != snapshot.get("dot_thread_sha256"):
                raise HelperError("dot-thread-changed")
            if outstanding.get("phase") == "send-intent":
                raise HelperError("dot-send-unknown", reason="owner-turn-not-recorded")
            prompt = outstanding["prompt"]
            if sha256_text(prompt) != outstanding.get("prompt_sha256"):
                raise HelperError("dot-pending-invalid", reason="prompt-sha256")
            try:
                _, response, completion = flow.wait_response(prompt, outstanding.get("nonce"), set(outstanding.get("baseline_ids", [])))
            except HelperError as exc:
                if exc.code != "timeout":
                    raise
                receipt["result"] = "pending"; receipt["answer_written"] = False; code = 76
                latest = getattr(flow, "last_response_snapshot", None)
                if isinstance(latest, dict):
                    progress = pending_progress(latest, prompt, outstanding.get("nonce"), set(outstanding.get("baseline_ids", [])))
                    if progress is not None:
                        expected_owner = outstanding.get("owner_message_sha256")
                        if expected_owner and progress.get("owner_message_sha256") != expected_owner:
                            raise HelperError("dot-owner-mismatch", send_may_have_completed=True)
                        target = Path(args.response_file)
                        progress_path = target.with_name(target.name + f".progress-{time.time_ns()}.json")
                        receipt["progress"] = write_private_text(progress_path, json.dumps(progress, ensure_ascii=False))
                        receipt["progress"]["nonterminal"] = True
            else:
                expected_owner = outstanding.get("owner_message_sha256")
                if expected_owner and completion.get("prompt_message_sha256") != expected_owner:
                    raise HelperError("dot-owner-mismatch", send_may_have_completed=True)
                receipt["response"] = write_response(Path(args.response_file), response)
                receipt["completion"] = completion
                if args.retain_pending:
                    receipt["pending_retained"] = True
                else:
                    clear_on_success = True
        elif args.operation == "clear-pending":
            if outstanding is None:
                raise HelperError("dot-pending-missing")
            if receipt["pending_turn"]["sha256"] != args.expected_pending_sha256:
                raise HelperError("pending-sha256-mismatch")
            pending_path.unlink()
            receipt["pending_cleared"] = True
        elif args.operation == "read":
            candidates = [m for m in snapshot["messages"] if m["role"] == "assistant" and m["text"].strip() and (not args.nonce or args.nonce in m["text"])]
            if not candidates:
                raise HelperError("dot-response-missing")
            message = candidates[-1]
            receipt["response"] = write_response(Path(args.response_file), message["text"])
            receipt["response_message_sha256"] = sha256_text(message["id"])
            receipt["historical_read_only"] = True
        elif args.operation == "approve":
            if not re.fullmatch(r"[a-f0-9]{64}", args.expected_context_sha256):
                raise HelperError("approval-context-sha256-invalid")
            receipt["approval"] = approve_once(flow, snapshot, args.expected_context_sha256, args.label)
        if "result" not in receipt:
            receipt["result"] = "complete"; code = 0
    except HelperError as exc:
        receipt.update(result="blocked", error=exc.code, evidence=exc.evidence)
        receipt["send_called"] = bool(flow and flow.send_attempted)
        receipt["send_button_result_confirmed"] = bool(flow and flow.send_confirmed)
        if receipt.get("send_called"):
            receipt["recovery"] = "inspect-own-Dot-message-or-read-by-nonce-before-any-resend"
    finally:
        if flow and flow.owned_prompt and not flow.send_attempted:
            try:
                receipt["draft_cleanup"] = flow.cleanup_unsent_draft()
            except HelperError as exc:
                receipt["draft_cleanup"] = {"action": "not-cleared", "error": exc.code}
        if browser:
            try:
                cleanup = browser.close_window()
            except Exception:
                cleanup = {"complete": False, "state": "cleanup-failure", "window_id": browser.window_id}
            browser.disconnect()
        receipt["cleanup"] = cleanup
        if acquired and intent_sha and flow and not flow.send_attempted and pending_path.exists():
            if pending_sha(pending_path) == intent_sha:
                pending_path.unlink()
                receipt["pending_cleared_before_send"] = True
        if acquired and clear_on_success and cleanup.get("complete") and pending_path.exists():
            expected_sha = receipt.get("pending_turn", {}).get("sha256")
            if pending_sha(pending_path) != expected_sha:
                code = 1
                receipt.update(result="blocked", error="pending-sha256-mismatch")
            else:
                try:
                    if args.receipt_file:
                        receipt["pending_clear_checkpoint"] = "response-written-before-marker-clear"
                        write_private_text(Path(args.receipt_file), json.dumps(receipt, ensure_ascii=False, indent=2))
                    pending_path.unlink()
                    receipt["pending_cleared"] = True
                except OSError:
                    code = 1
                    receipt.update(result="blocked", error="pending-clear-failed")
        if acquired:
            mutex.release(cleanup)
            receipt["mutex"] = mutex.receipt()
        if channel_acquired:
            channel.release()
        if not cleanup.get("complete"):
            code = 1
        if args.receipt_file:
            write_private_text(Path(args.receipt_file), json.dumps(receipt, ensure_ascii=False, indent=2))
        print(json.dumps(receipt, ensure_ascii=False))
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    return code


if __name__ == "__main__":
    sys.exit(main())
