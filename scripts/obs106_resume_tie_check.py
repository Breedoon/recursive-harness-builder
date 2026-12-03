#!/usr/bin/env python3
"""obs-106 targeted check: a resume must not cut a turn whose final thinking and
text rows share one millisecond.

Builds a synthetic session shaped like the proc-work trunk's 2026-12-03 08:13Z
turn (tool_use -> tool_result -> thinking row and text row with the SAME
timestamp), optionally runs OBS's prepare_session_replay on it, then resumes it
with the real bundled CLI pointed at a closed port (no API call is made or
billed). The CLI writes its "Continue from where you left off." row while
loading, before any request, so the file shows which row it resumed from.

Usage: obs106_resume_tie_check.py [--no-prepare]
Exit 0 when the result matches the expectation (with prepare: no Continue row;
with --no-prepare: the Continue row appears, i.e. the bug reproduces).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import http.server
import tempfile
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from obs_agent.jsonl_replay import prepare_session_replay  # noqa: E402

CLI = sorted(glob.glob("/workspace/obs/.venv/lib/python3*/site-packages/claude_agent_sdk/_bundled/claude"))[0]


def rows(session_id: str, cwd: str) -> list[dict]:
    base = {"isSidechain": False, "userType": "external", "cwd": cwd, "sessionId": session_id,
            "version": "2.1.59", "gitBranch": ""}
    u1, a1, r1, th, tx = (str(uuid.uuid4()) for _ in range(5))
    model = "claude-opus-4-5"
    return [
        {**base, "type": "user", "uuid": u1, "parentUuid": None, "timestamp": "2026-12-03T08:13:18.591Z",
         "message": {"role": "user", "content": "Read the inbox, then answer."}},
        {**base, "type": "assistant", "uuid": a1, "parentUuid": u1, "timestamp": "2026-12-03T08:13:20.827Z",
         "message": {"id": "msg_a1", "type": "message", "role": "assistant", "model": model,
                     "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                  "input": {"command": "echo inbox", "description": "read"}}],
                     "stop_reason": "tool_use", "stop_sequence": None,
                     "usage": {"input_tokens": 1, "output_tokens": 1}}},
        {**base, "type": "user", "uuid": r1, "parentUuid": a1, "timestamp": "2026-12-03T08:13:20.946Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                                  "content": "inbox: 1 message"}]},
         "toolUseResult": {"stdout": "inbox: 1 message", "stderr": "", "interrupted": False}},
        {**base, "type": "assistant", "uuid": th, "parentUuid": r1, "timestamp": "2026-12-03T08:13:29.238Z",
         "message": {"id": "msg_final", "type": "message", "role": "assistant", "model": model,
                     "content": [{"type": "thinking", "thinking": "Reply briefly.", "signature": "sig"}],
                     "stop_reason": None, "stop_sequence": None,
                     "usage": {"input_tokens": 1, "output_tokens": 1}}},
        {**base, "type": "assistant", "uuid": tx, "parentUuid": th, "timestamp": "2026-12-03T08:13:29.238Z",
         "message": {"id": "msg_final", "type": "message", "role": "assistant", "model": model,
                     "content": [{"type": "text", "text": "Final reply that must survive the resume."}],
                     "stop_reason": "end_turn", "stop_sequence": None,
                     "usage": {"input_tokens": 1, "output_tokens": 1}}},
    ]


class _FakeAnthropic(http.server.BaseHTTPRequestHandler):
    """Minimal local /v1/messages: records each request body, answers "ok"."""

    requests: list[dict] = []

    def log_message(self, *args):  # quiet
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        if "/messages/count_tokens" in self.path:
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"input_tokens": 10}')
            return
        _FakeAnthropic.requests.append(payload)
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_fake", "type": "message", "role": "assistant", "model": payload.get("model", "x"),
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": "ok"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                               "usage": {"output_tokens": 1}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for name, data in events:
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        else:
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            message = dict(events[0][1]["message"])
            message.update({"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})
            self.wfile.write(json.dumps(message).encode())


def _replayed_tail(request: dict) -> list[str]:
    out = []
    for message in request.get("messages", [])[-4:]:
        content = message.get("content")
        if isinstance(content, str):
            out.append(f"{message['role']}:str:{content[:60]}")
            continue
        parts = []
        for block in content:
            kind = block.get("type")
            parts.append(f"text:{block.get('text', '')[:60]}" if kind == "text" else kind)
        out.append(f"{message['role']}:" + "|".join(parts))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-prepare", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="obs106-") as tmp:
        tmp_path = Path(tmp)
        cwd = tmp_path / "work"
        cwd.mkdir()
        config_dir = tmp_path / "claude-config"
        session_id = str(uuid.uuid4())
        project_dir = config_dir / "projects" / str(cwd).replace("/", "-").replace(".", "-")
        project_dir.mkdir(parents=True)
        path = project_dir / f"{session_id}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows(session_id, str(cwd))))
        receipt = None
        if not args.no_prepare:
            receipt = prepare_session_replay(session_id=session_id, cwd=cwd, source_path=path)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAnthropic)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE")) and k != "CLAUDECODE"}
        env.update({"CLAUDE_CONFIG_DIR": str(config_dir), "ANTHROPIC_API_KEY": "obs106-dummy",
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
                    "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_MAX_RETRIES": "0", "DISABLE_TELEMETRY": "1",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
        before = path.read_text()
        proc = subprocess.Popen([CLI, "-p", "--resume", session_id, "--model", "claude-haiku-4-5", "say ok"],
                                cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = proc.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        server.shutdown()
        main_requests = [r for r in _FakeAnthropic.requests if len(r.get("messages", [])) > 1]
        text = path.read_text()
        new_rows = [json.loads(line) for line in text.splitlines()[len(before.splitlines()):] if line.strip()]
        continued = "Continue from where you left off." in text
        print(json.dumps({"prepare": not args.no_prepare,
                          "overlays": None if receipt is None else receipt.get("overlay_count"),
                          "nudge": None if receipt is None else [o.get("timestamp_nudge") for o in receipt.get("overlays", [])],
                          "cli_exit": proc.returncode, "continue_row_written": continued,
                          "new_rows": [(r.get("type"), (r.get("message") or {}).get("model"),
                                        str(r.get("parentUuid"))[:8]) for r in new_rows],
                          "replayed_tail": _replayed_tail(main_requests[-1]) if main_requests else None,
                          "stdout": out[-200:], "stderr": err[-300:]}, indent=2))
        survived = bool(main_requests) and any(
            "Final reply that must survive" in json.dumps(m) for m in main_requests[-1].get("messages", []))
        if args.no_prepare:
            return 0 if continued and not survived else 1
        return 0 if survived and not continued else 1


if __name__ == "__main__":
    raise SystemExit(main())
