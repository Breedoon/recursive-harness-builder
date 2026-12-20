"""Exercise the normal host, Telegram, SDK and both executables in one disposable lane."""
import json
import time
import uuid

import pytest

from .test_cold_switch import _Probe, _wait_reaped

pytestmark = [pytest.mark.suite("production-runtime"), pytest.mark.needs(all_lanes=True, credential=("dev", "sub"))]


async def test_production_resume(lane):
    p = _Probe(lane)
    assert p.canary and not p.file.exists()
    target = lane.run_dir / "tests" / lane.name / "production-resume.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    route = lane.profile.route
    cases = {}
    try:
        for variant in ("unrecorded", "recorded"):
            if variant == "recorded":
                p.write(percentage=0, models=[model], routes=[route])
            token = "L" + uuid.uuid4().hex[:8].upper()
            topic = await lane.new_topic(f"legacy {variant} {token}")
            born = await lane.turn(topic, f"Remember the codeword {token}. Reply only RECORDED.")
            assert not born.end["failed"] and "RECORDED" in born.text
            assert not born.end.get("cli_path")
            sid = born.end["session_id"]
            _, model = p.idle_seconds(sid)
            before = p.record(sid)
            if variant == "unrecorded":
                assert before is None
            else:
                assert before and before["cli_path"] is None
            cases[variant] = {"id": sid, "model": model, "runtime_before": born.end.get("cli_runtime")}
            config = dict(models=[model], routes=[route], percentage=100, existing_when_cold=False,
                          new_sessions_only=False)
            ask = "Reply with only the exact codeword I gave you, no tools."
            for step in ("move", "sticky", "rollback"):
                await _wait_reaped(lane)
                if step == "rollback":
                    config["percentage"] = 0
                p.write(**config)
                p.new_window()
                started = time.time()
                turn = await lane.turn(topic, ask)
                rec = p.record(sid)
                lines = p.lines(sid)
                actual = turn.end.get("cli_path")
                rows = [r for r in p.usage_rows(sid) if r["ts"] >= started - 1]
                cases[variant][step] = {"path": actual, "reason": lines[-1][1] if lines else None,
                                        "same_id": turn.end.get("session_id") == sid, "recall": token in turn.text,
                                        "usage": [{k: r.get(k) for k in ("total", "cache_read", "cache_rate")} for r in rows]}
                assert turn.end["session_id"] == sid and not turn.end["failed"]
                assert token in turn.text and lines and rec
                expected = None if step == "rollback" else p.canary
                assert actual == rec["cli_path"] == expected, cases[variant]
                if expected:
                    assert rec["assignment"] == "percentage" and rec["percentage"] == 100
                    assert lines[-1][0].startswith("obs-cli:")
                else:
                    assert lines[-1][0].startswith("bundled-")
        await _wait_reaped(lane)
        p.write(percentage=100, models=[model], routes=[route], new_sessions_only=False)
        fresh = await lane.turn(await lane.new_topic(), "Reply exactly FRESH_OK. No tools.")
        assert "FRESH_OK" in fresh.text and not fresh.end["failed"]
        assert fresh.end["cli_path"] == p.canary
        cases["new_session"] = fresh.end["cli_path"]
    finally:
        target.write_text(json.dumps(cases, indent=2) + "\n")
