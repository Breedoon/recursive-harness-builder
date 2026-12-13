# Fleet-down signal (obs-89)

On 2026-11-10 `/workspace` became unreadable and every agent turn failed. OBS posted one raw
error per topic, then suppressed every repeat, and the fleet was silent for 80 minutes until
Daniel noticed. This is the signal that was missing. Code: `src/obs_agent/fleet_health.py`,
wired into `telegram.py` (`_observe_fleet_turn`, `_handle_fleet_transition`,
`_post_fleet_notice`).

## What it does

1. **Detects.** Every finished route turn in `_run_and_send` is reported once: a failed turn with
   its error class, or a real model turn that worked. When the **same error class** hits **5
   different routes inside 5 minutes**, the fleet is `fleet_down`.
2. **Tells Daniel once.** One plain line to his private chat with the bot (the
   `telegram_principal_user_id`), for example
   `Agents are failing across the board since 15:52. Checking.` (Warsaw time, the first failure of
   the burst). Owner decision (obs-89, 2026-12-13): the destination is that private chat, the same
   place `obs-fleetwatch` sends to, not a group topic, because a topic can itself be what is
   failing. It is sent through the primary (polling) bot, never the failing route's own bot (that
   bot is used only while no primary bot is set yet, before the first inbound update after a start).
   While the last line Daniel got is a "down" line, a second one is not sent unless 10 minutes have
   passed; a down line that follows a sent "working again" is always sent.
3. **Writes a state file** (below): immediately on every state change, and otherwise one heartbeat a
   minute while OBS runs (a finished turn does not write). Retried every 5 s after a failed write.
4. **Recovers.** The state goes back to `ok` (and the per-topic suppression, `_auto_delivery_backoff`,
   is cleared at that moment, so the next error in any topic is shown instead of "repeat failure,
   error message suppressed") when at least 2 routes that failed in the episode have since worked and
   fewer than 5 routes are still failing with that class. The line
   `Agents are working again (they were failing since 15:52).` is sent only after the fleet has stayed
   `ok` for 5 minutes; a re-trip inside those 5 minutes cancels it, so a flap never leaves "working
   again" as Daniel's last word while the fleet is down.

A failure of an *ordinary* kind is never counted: credit or rate limits, "prompt is too long",
other 4xx request errors, interrupts, a turn stopped by `/stop`, and every failure while a
maintenance restart is under way (it kills the CLIs on purpose).

## Error classes

`classify_error(error_text, exception)` walks the exception's `__cause__`/`__context__` chain and the
text. Classes: `permission-denied`, `disk-full`, `read-only-filesystem`, `too-many-open-files`,
`out-of-memory`, `auth-failed` (401/403, revoked token), `upstream-5xx`, `connection-failed`,
`cli-killed` (exit code 143/137/-15/-9), `cli-crashed`, and `error:<ExceptionName>` for an unknown
exception. Unrecognized plain error text is ordinary and not counted. The three failure shapes of
2026-11-10 (a 502 "Permission denied" from the proxy, the hook check that failed on a
`PermissionError`, the unreadable Spark key) all classify as `permission-denied`.

## Thresholds and where they come from

- **5 routes, 5 minutes.** On 2026-11-10 the first 15 mid-turn routes died with 502 inside 5.5
  minutes (14:55:26-15:00:52) and 21 routes were hit in all (`STAB-B-report.md` section 4). In
  production's last two days of logs the only burst was 24 routes in two minutes (CLIs killed by
  SIGTERM in a headroom incident); a lone error on one route happened zero times. Five is far
  above one flaky topic and above the handful of ordinary API errors a busy day has.
- Environment overrides: `OBS_FLEET_DOWN_ROUTES`, `OBS_FLEET_DOWN_WINDOW_SECONDS`,
  `OBS_FLEET_HEALTH_FILE` (empty string: no file), `OBS_FLEET_DOWN_CHAT_ID` (empty string: no Telegram
  line; test lanes use it).

## State file

All detector state is touched only on the event loop; the one thread hop is the file write itself
(the content is built on the loop and handed over finished).

Path: `<state dir>/fleet-health.json`, where the state dir is the directory of
`telegram_state_db_path`. In production that is
`/workspace/runtime/state/fleet-health.json` in the container, which the host sees as
`/data/scratch/obs-test/runtime/state/fleet-health.json`. It is replaced atomically (temp file in
the same directory, fsync, `os.replace`, mode 0644), so a reader sees the old file or the new one.

```json
{
 "schema": 1,
 "state": "fleet_down",                 // "ok" | "fleet_down"
 "since": "2026-11-10T14:55:26Z",       // when this state began (fleet_down: first failure of the burst)
 "since_epoch": 1789052126.0,
 "error_class": "permission-denied",    // fleet_down: the tripped class; ok: the class with most failing routes now, or null
 "routes": 9,                           // distinct routes failing with that class in the window (fleet_down: still failing)
 "threshold_routes": 5,
 "window_seconds": 300.0,
 "last_failure": "2026-11-10T15:00:52Z",
 "last_success": null,
 "updated": "2026-11-10T15:01:00Z",     // heartbeat, at most 60 s old while OBS runs
 "updated_epoch": 1789052460.0,
 "started": "2026-11-10T14:00:00Z",     // this OBS process
 "pid": 12345,
 "owes_all_clear": true,                // a "failing" line was sent and no "working again" line yet
 "since_said_epoch": 1789052126.0       // the since in that failing line
}
```

A `fleet_down` in the file survives an OBS restart for up to 6 hours. Separately, `owes_all_clear`
survives any restart (no age limit): after a restart the 5-minute ok dwell starts again and "working
again" is sent when it completes, with no second "failing" line for the same outage; if the fleet
trips again meanwhile the episode stays open and the one "working again" comes at its end. An owed line about an episode more than 24 hours old is dropped silently at start. A state file that is valid JSON but not an object is treated like a corrupt one (start clean, keep writing). The state is written at the moment of the all-clear, before the line is posted.

## Host watchdog (`obs-fleetwatch`)

fleetwatch's F5 canary check already reads a JSON file from the host, requires `field == "ok"` and an
mtime younger than `max_age_seconds`. This file fits it with no code change; add to
`canaries` in `config.production.json` **after** the release is live (a missing file is a finding):

```json
{"name": "obs-fleet-health",
 "path": "/data/scratch/obs-test/runtime/state/fleet-health.json",
 "max_age_seconds": 300, "field": "state"}
```

`state == "fleet_down"` then reads as `canary:obs-fleet-health state=fleet_down`, and a heartbeat
older than 5 minutes (OBS hung or gone) reads as stale.

## Tests

`tests/test_fleet_health.py` (classification, threshold, scattered errors, recovery and the
flap sequence, dwell, cooldown defaults, write rate, state-file atomicity and failure) and
`tests/test_fleet_health_telegram.py` (the real `handle_message` -> `_run_and_send` path: one line at
the fifth route through the primary bot, one delayed recovery line, suppression reset, detector
touched only on the loop). They never
run on obs-test (Testing Protocol L9); they ran in a throwaway `--network none`, read-only host
container, as the release report records.

## Cache safety

No request, system prompt, tool list, history or session code changes. `telegram.py` is a
`CACHE-PREFIX` file, so the cache gate still needs a report for the release candidate that
contains this change; the change itself runs after a turn has finished.
