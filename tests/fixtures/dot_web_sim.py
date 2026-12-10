"""Offline stand-in for the deployed ``dot-web`` helper (same CLI and receipt contract).

The simulated Dot is one persistent thread in a JSON file. Like the real helper,
each step holds one account lock, a detached send writes one shared pending-turn
marker, a second send is refused while that marker exists, and collect clears it
only when it returns the answer to that exact owner turn. Every message the
"UI" receives is appended to ``sends.log`` so tests can count real sends.

Environment: DOT_SIM_DIR (thread, lock, log), DOT_SIM_PENDING (marker path),
DOT_SIM_REPLY_AFTER (collects before Dot answers, default 1),
DOT_SIM_SEND_SLEEP (seconds held inside the send step), DOT_SIM_CRASH
("after-render" kills the helper after the message is in the thread but before
any receipt or marker is written).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

PENDING_SCHEMA = "dot-web.pending-turn.v1"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_private(path: Path, text: str) -> dict:
    payload = text if not text or text.endswith("\n") else text + "\n"
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)
    return {"path": str(path), "sha256": sha(payload)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", required=True)
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--stable-seconds", type=float, default=2)
    parser.add_argument("--receipt-file")
    parser.add_argument("--pending-file")
    sub = parser.add_subparsers(dest="operation", required=True)
    send = sub.add_parser("send")
    send.add_argument("--stdin", action="store_true", required=True)
    send.add_argument("--response-file", required=True)
    send.add_argument("--nonce")
    send.add_argument("--detach", action="store_true", required=True)
    collect = sub.add_parser("collect")
    collect.add_argument("--response-file", required=True)
    collect.add_argument("--expected-pending-sha256")
    clear = sub.add_parser("clear-pending")
    clear.add_argument("--expected-pending-sha256", required=True)
    args = parser.parse_args()

    root = Path(os.environ["DOT_SIM_DIR"])
    pending = Path(args.pending_file or os.environ["DOT_SIM_PENDING"])
    thread_path = root / "thread.json"
    receipt = {"schema": "dot-web/1", "operation": args.operation, "send_called": False}
    code = 1
    lock = open(root / "account.lock", "a+")
    try:  # the one account mutex, held for the whole step; like the real one, it never waits
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        receipt.update(result="blocked", error="mutex-busy")
        if args.receipt_file:
            Path(args.receipt_file).write_text(json.dumps(receipt))
        return 1
    try:
        thread = json.loads(thread_path.read_text()) if thread_path.exists() else []

        def save():
            thread_path.write_text(json.dumps(thread))

        outstanding = json.loads(pending.read_text()) if pending.exists() else None
        if outstanding is not None:
            receipt["pending_turn"] = {"sha256": hashlib.sha256(pending.read_bytes()).hexdigest(), "owner": outstanding["owner"]}
        if args.operation == "send":
            if outstanding is not None:
                receipt.update(result="blocked", error="dot-turn-pending")
                return 1
            prompt = sys.stdin.read()
            # Dot's editor drops blank lines and leading spaces; the real helper then refuses to send.
            if prompt != "\n".join(line.lstrip() for line in prompt.splitlines() if line.strip()):
                receipt.update(result="blocked", error="prompt-readback-mismatch")
                return 1
            time.sleep(float(os.environ.get("DOT_SIM_SEND_SLEEP", "0")))
            baseline = [m["id"] for m in thread]
            message = {"id": uuid.uuid4().hex, "role": "user", "text": prompt, "order": len(thread)}
            thread.append(message)
            save()
            receipt["send_called"] = True
            with open(root / "sends.log", "a") as log:
                log.write(json.dumps({"owner": args.owner, "prompt_sha256": sha(prompt)}) + "\n")
            if os.environ.get("DOT_SIM_CRASH") == "after-render":
                os._exit(9)
            marker = {"schema": PENDING_SCHEMA, "owner": args.owner, "prompt": prompt, "prompt_sha256": sha(prompt),
                      "nonce": args.nonce, "baseline_ids": baseline, "collects": 0}
            pending.write_text(json.dumps(marker, sort_keys=True))
            receipt.update(result="sent-pending", send_acceptance={"accepted": True, "prompt_message_sha256": sha(message["id"])},
                           pending_turn={"sha256": hashlib.sha256(pending.read_bytes()).hexdigest(), "owner": args.owner})
            code = 0
        elif args.operation == "collect":
            if outstanding is None:
                receipt.update(result="blocked", error="dot-pending-missing")
                return 1
            if args.expected_pending_sha256 and receipt["pending_turn"]["sha256"] != args.expected_pending_sha256:
                receipt.update(result="blocked", error="pending-sha256-mismatch")
                return 1
            owner = [m for m in thread if m["role"] == "user" and m["text"] == outstanding["prompt"]
                     and m["id"] not in outstanding["baseline_ids"]][-1]
            # Like the real UI, the owner message's id changes after the send is acknowledged.
            if not owner.get("renumbered"):
                owner["id"], owner["renumbered"] = uuid.uuid4().hex, True
                save()
            seen = int((root / "collects").read_text()) + 1 if (root / "collects").exists() else 1
            (root / "collects").write_text(str(seen))
            answers = [m for m in thread if m["role"] == "assistant" and m["order"] > owner["order"]]
            if not answers and seen < int(os.environ.get("DOT_SIM_REPLY_AFTER", "1")):
                receipt.update(result="pending")
                code = 76
                return code
            if not answers:
                question = outstanding["prompt"].split("\n", 1)[0]
                thread.append({"id": uuid.uuid4().hex, "role": "assistant", "order": len(thread),
                               "text": "Dot answer to: " + question + "\n" + (outstanding.get("nonce") or "")})
                save()
                answers = [thread[-1]]
            answer = answers[-1]
            receipt["response"] = write_private(Path(args.response_file), answer["text"])
            receipt["completion"] = {"prompt_message_sha256": sha(owner["id"]), "response_message_sha256": sha(answer["id"]),
                                     "nonce_matched": bool(outstanding.get("nonce") and outstanding["nonce"] in answer["text"])}
            pending.unlink()
            receipt["pending_cleared"] = True
            receipt["result"] = "complete"
            code = 0
        elif args.operation == "clear-pending":
            if outstanding is None or receipt["pending_turn"]["sha256"] != args.expected_pending_sha256:
                receipt.update(result="blocked", error="pending-sha256-mismatch")
                return 1
            pending.unlink()
            receipt.update(result="complete", pending_cleared=True)
            code = 0
        return code
    finally:
        receipt["cleanup"] = {"complete": True}
        if args.receipt_file:
            Path(args.receipt_file).write_text(json.dumps(receipt))
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
