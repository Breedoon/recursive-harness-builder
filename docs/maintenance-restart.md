# OBS restart and shutdown: maintenance, kill switch, durable shutdown resume, crash recovery

History: the opt-in maintenance restart was added 2026-09-25 on Daniel's request
(OBS `0c85907`, `4c84f0e`, `5e8a93a`). On 2026-09-26 Daniel asked to make it the
default for planned restarts, with a flag for the plain restart, and to cover
crashes too ("crashes do randomly kill agents like that sometimes"). That is
this version (vault-u3b.70).

## Planned shutdown for computer maintenance

- **`/shutdown`** stops OBS only. The computer and container stay on. No interrupted
  agents auto-resume when OBS next starts.
- **`/shutdown_autoresume`** stops OBS only after saving all active, non-stopped
  agents to a durable one-shot `shutdown-resume.json` checkpoint. At the next OBS
  startup they resume, **without a time limit**, even if the computer was off for
  days. Idle agents are not started just because they exist.
- Both commands are global (not topic/tree scoped), use the existing authorized
  user allowlist, and take no arguments. They do not power off the host.
- For computer maintenance: send `/shutdown_autoresume`, wait for the staged
  confirmation, then shut down the computer gracefully by its normal controls.
  Docker/container boot startup and Supervisor autostart launch OBS when the
  computer returns. Do not explicitly Docker-stop the `unless-stopped` container
  as a substitute for host shutdown, because that prevents its boot autostart.
- If the computer is staying on, explicitly start OBS with
  `supervisorctl start obs-telegram-prod` inside the container. OBS cannot receive
  Telegram commands while it is stopped.
- Resume is continuation from saved conversation state, not process suspension.
  An in-flight command may have completed its side effect; the appended resume
  note tells each agent to verify before repeating it.

The daemon writes and fsyncs its checkpoint and shutdown latch before launching
`supervisorctl stop obs-telegram-prod` in a detached session. Supervisor leaves the
program `STOPPED`, rather than autorestarting it. The host's 20-second recovery
timer checks the latch and must not undo that intentional stop. The wrapper
clears the latch only when a new OBS launch actually occurs; it does not delete
the resume checkpoint. On startup the daemon consumes the checkpoint before
acting, retaining its original shutdown timestamp for outage inbox handling and
late-parent-callback attribution. `/shutdown` and `/restart plain` discard any
pending shutdown or ordinary maintenance checkpoint.

The checkpoint is refreshed after the confirmation send and delay, immediately
before the stop, so agents that completed or were explicitly stopped during that
wait are excluded, and newly active turns/queued messages are included. The final
snapshot-to-stop section is synchronous (no event-loop admission gap). The
Supervisor client survives in its own process session and its exit status is
checked; a preparation/control failure while OBS is still alive removes the
staged checkpoint/latch, re-enables normal operation and reports the failure.

Deployment must include both companion scripts, installed atomically (never edit
a running wrapper in place):

- `deploy/obs-telegram-prod-wrapper.sh` →
  `/workspace/runtime/bin/obs-telegram-prod-wrapper.sh` in the container.
- `deploy/ensure-obs-test-running.sh` →
  `/home/breedoon/infrastructure/obs-test/ensure-obs-test-running.sh` on the host.

Other runtime scripts versioned here (obs-15 U2, 2026-10-20; before that they lived only
in the runtime, untracked). Install each atomically (`install -m 755 SRC DST.new && mv DST.new DST`,
never `cp` over a running bash script, which reads its file incrementally), then restart only the
program that runs it:

- `deploy/cliproxy-watchdog.sh` → `/workspace/runtime/bin/cliproxy-watchdog.sh`
  (supervisord `cliproxy-watchdog`). Its freeze branches are tested by
  `tests/test_cliproxy_watchdog_freeze.py`, which sources it with `CLIPROXY_WATCHDOG_SOURCE_ONLY=1`.
- `deploy/codex-reset-watcher.py` → `/workspace/runtime/bin/codex-reset-watcher.py`
  (supervisord `codex-reset-watcher`, normally STOPPED). Its `supervisorctl stop|start
  obs-telegram-prod` now asks the vault freeze tool first (`tests/test_codex_reset_watcher_freeze.py`).
- `deploy/cliproxy/PATCHES.md` → `/workspace/runtime/cliproxy/PATCHES.md`: provenance and
  rebuild steps for the local CLIProxyAPI build. The canonical copy is this one.

Every caller that restarts a shared service consults the shared-service freeze tool
(`scripts/ops/freeze.py` in the vault, `freeze.py check --command "<what it will run>"`, exit 3 =
blocked) and fails open; see `src/obs_agent/freeze_guard.py` and the vault procedure
`Agent Operations/procedures/registry/freeze.md`.

The container latch defaults to `/workspace/runtime/state/obs-telegram-prod.shutdown`
(`OBS_SHUTDOWN_SENTINEL`). Its bind-mounted host path defaults to
`/data/scratch/obs-test/runtime/state/obs-telegram-prod.shutdown`
(`OBS_TELEGRAM_PROD_SHUTDOWN_FILE` in the host recovery script). These must name the
same file if the runtime mount or configuration changes. The existing independent
host/container recovery-disable files retain their previous behavior.

## Cache-safe launch selection (vault-nsha)

All Supervisor starts use the installed controller at
`/workspace/runtime/bin/obs-cache-launch-control` before importing the daemon.
Its own Python package is copied independently of the mutable development checkout,
so even syntax errors in candidate gate code cannot bypass fallback selection.
The selected snapshot's `src` is first on `PYTHONPATH`, so the daemon, delayed
imports and cache proxy all use the same admitted bytes. `.env`, `.venv` and
`.obs-agent` stay shared; source rollback is not a dependency/database rollback.
Maintenance checks from a saved release still check `/workspace/obs`, not themselves.
The wrapper bounds admission to 45 s, then independently verifies only the saved
fallback within 10 s (each command has a 2 s forced-kill grace); a hung Git/clone
or report read cannot keep an empty wrapper alive indefinitely. Test-only timings
can be shortened with `OBS_CACHE_LAUNCH_TIMEOUT_SECONDS` and
`OBS_CACHE_FALLBACK_TIMEOUT_SECONDS`. If both commands fail/time out, the wrapper
starts current code and writes an emergency bypass even without a Python audit.
An early TERM/INT trap records the kill switch before admission begins and kills
only the tracked controller process group (including descendants), so a stop cannot
leave an abandoned admission writing state or accidentally resume a crash checkpoint.
Selection output is temporary under the runtime state directory, overridable by
`OBS_CACHE_SELECTION_DIR` for isolated tests; the wrapper removes it after use.

Deployment order, after tests and the matching scratch regression:

1. Install the controller atomically (does not restart OBS):
   `env PYTHONPATH=/workspace/obs/src /workspace/obs/.venv/bin/python -m obs_agent.cache_launch --install-control /workspace/runtime/bin/obs-cache-launch-control`.
   Post-deploy agent shells inherit the saved release on `PYTHONPATH`; pinning the
   candidate source here prevents silently reinstalling an older controller.
2. Seed a gated baseline through the installed controller before exposing the wrapper:
   `env PYTHONPATH=/workspace/runtime/bin/obs-cache-launch-control /workspace/obs/.venv/bin/python -m obs_agent.cache_launch --repo /workspace/obs`.
   Require `admitted`, not `emergency-current`; a known gated older clean clone
   may be seeded instead if current work lacks evidence. Give that clone the
   production `.env`, `.venv` and `.obs-agent` links before seeding. Do not use
   the mutable running-code record alone as proof of admission.
3. Copy `deploy/obs-telegram-prod-wrapper.sh` to a sibling temporary file at its
   installed path and atomically rename it, then coordinate a maintenance restart.
4. Verify the live daemon's module path, its running-code record, proxy health
   hash and `state/obs-admitted-releases/launches.jsonl`, then run the production
   regression. Do not claim a crash was tested merely because a restart succeeded;
   the isolated wrapper test exercises dirty fallback without killing production.

Install a fresh controller when changing the launch/gate implementation. Keep the
last admitted snapshot; do not delete releases while a daemon may be running from
one. A missing/corrupt fallback or changed external CLIProxyAPI means the selector
logs an emergency current-code start rather than creating an outage. The kill
switch and snapshot/resume semantics below are unchanged. Restoring the old wrapper
by atomic rename rolls back selection without touching the development checkout.

## Shared-service freezes (ops-47.6)

The Work Registry can declare a freeze with the vault tool
`Projects/Personal Projects/Agentic/Agent Operations/scripts/ops/freeze.py` while
something depends on OBS's exact running identity (procedure
`Agent Operations/procedures/registry/freeze.md`). Its Bash hook only sees commands an
agent types, so OBS's own restart and deploy entry points ask the tool themselves
(`src/obs_agent/freeze_guard.py`, which runs `freeze.py check --command ...`):

- `python -m obs_agent.maintenance_restart` (and `--plain`) refuses with exit 4 during
  a freeze that covers it (`obs-restart`, `all-shared`; `supervisor` for `--plain`).
  The freeze owner, or someone it cleared, sets `OPS_FREEZE_ACK=<freeze id>`.
- The cache-gate pre-push hook refuses a push to main from a frozen checkout
  (`obs-source`, i.e. `/workspace/obs`) with exit 3, before the cache gate runs.
- Daniel's own Telegram `/restart`, `/restart plain` and `/maintenance_restart` are
  never refused: OBS logs a warning and posts one line naming the freeze, then restarts.
- Hand-sent `kill -USR1` to `telegram_main` is the same restart; the vault hook's
  `obs-restart` scope covers it.
- Every check fails open: a missing, crashing or slow (>10 s) freeze tool, or a corrupt
  state file, lets the restart proceed and only logs the error.

Tests: `tests/test_freeze_guard.py` runs the real vault tool against isolated state;
`tests/conftest.py` keeps every test off the production freeze file.

## Restart and crash paths (unchanged five-minute window)

- **Maintenance restart — the default for planned restarts.** Agents that are
  mid-turn are snapshotted and resumed automatically after the restart.
  - Telegram: `/restart` (alias: `/maintenance_restart`).
  - Shell, in the OBS container:
    `/workspace/obs/.venv/bin/python -m obs_agent.maintenance_restart`
    (sends SIGUSR1 to `telegram_main`).
  - Directly: `kill -USR1 <telegram_main pid>` — the Python process, not the
    supervisord wrapper.
- **Plain restart — the kill switch.** Every running CLI dies and **nothing
  resumes**.
  - Telegram: `/restart plain`.
  - Shell: `/workspace/obs/.venv/bin/python -m obs_agent.maintenance_restart --plain`
    (runs `supervisorctl restart obs-telegram-prod` in its own session, so it
    survives when the stop kills the shell it was typed in).
  - `supervisorctl restart obs-telegram-prod` or `supervisorctl stop
    obs-telegram-prod` themselves.
  - `/stop`, `/stop_branch` and `/stop_tree` still stop agents, and **stopped
    agents are never resumed** by any restart or crash.
  - **Keep OBS down for more than 5 minutes:** ordinary maintenance and crash
    snapshots do not resume. The explicitly staged `/shutdown_autoresume`
    checkpoint is the sole no-expiry exception; ordinary graceful shutdown still
    clears crash recovery and does not automatically stage a durable checkpoint.
- **Crash** (out-of-memory kill, the cache-proxy watchdog, an unhandled exit):
  agents that were mid-turn resume automatically, like a maintenance restart,
  with a note saying OBS restarted unexpectedly.

## How each path is told apart

- The daemon writes `crash-resume.json` next to the Telegram state DB every
  `OBS_CRASH_RESUME_SNAPSHOT_SECONDS` (default 15 s; `0` turns crash resume
  off). It lists every mid-turn route in the same format as the maintenance
  marker. It is written by a timer, not a signal handler, because an OOM kill
  can be a SIGKILL that no handler sees.
- **Kill switch = SIGTERM.** `supervisorctl stop|restart` TERMs the whole
  process group. Two independent guards then discard the crash snapshot:
  1. `telegram_main`'s SIGTERM handler renames it to
     `crash-resume.json.killswitch`, and the process dies with 143 as before.
     It is a Python-level handler, so it runs even when the event loop is busy.
  2. The supervisord wrapper's TERM trap touches the kill-switch sentinel
     (`OBS_KILLSWITCH_SENTINEL`, default
     `/workspace/runtime/state/obs-telegram-prod.killswitch`). The next daemon
     sees it, discards the crash snapshot, and deletes the sentinel.

  A maintenance restart also ends in a group SIGTERM, so both guards fire
  there too. That is fine: the maintenance marker is a separate file and wins.
- **Crash = no SIGTERM to the wrapper.** OOM kills and unhandled exits never
  reach either guard, so the snapshot survives and is resumed.
- **Dead cache proxy.** The wrapper's watchdog used to SIGTERM `telegram_main`
  after three failed `/health` checks. That looked like a restart and resumed
  nothing (the 2026-09-24/25 "crashes", vault-u3b.73). It now sends SIGUSR1, a
  maintenance restart. If `telegram_main` has not exited 30 s later
  (`OBS_WRAPPER_MAINTENANCE_EXIT_WAIT_SECONDS`), it gets SIGKILL and the crash
  snapshot resumes the agents instead.

## On startup

1. The kill-switch sentinel is consumed; if it was present, the crash snapshot
   is discarded.
2. `shutdown-resume.json`, `maintenance-resume.json` and `crash-resume.json`
   are each **renamed to `*.consumed` and directory-fsynced before anything acts
   on them**, so a crash loop cannot replay the same checkpoint.
3. **5-minute window (Daniel, 2026-09-26 11:02Z):** a maintenance marker or
   crash snapshot resumes only if its **last write is at most 5 minutes old**
   when the new daemon starts (`OBS_MAINTENANCE_RESUME_MAX_AGE_SECONDS`,
   default 300 s; was 900 s). The crash snapshot is rewritten every 15 s, so a
   quick crash plus supervisord autorestart still resumes, while a server that
   stayed down longer than 5 minutes (unplugged, stopped) resumes nothing.
   Age = time since the older of the file's `requested_at` stamp and its
   mtime. Files outside the window,
   corrupt files and unknown versions are ignored.
4. An explicit durable shutdown checkpoint wins regardless of outage length;
   otherwise a fresh maintenance marker wins, then a fresh crash snapshot.
   Corrupt, unsupported-version, non-finite or future-dated markers are ignored.
5. Each recorded route gets a new turn in its own topic:
   - A note comes first: "restarted for maintenance" or "restarted
     unexpectedly (a crash…)". It tells the agent that a tool call in flight
     may or may not have taken effect, so it must verify before repeating
     anything. After a crash, the turn may also have finished already; the
     agent then replies with one line and stops.
   - Queued messages are replayed after the note.
   - The normal JSONL health recovery repairs poisoned tails from the kill.
   - **First turns (vault-1i53).** OBS records a new session's id from the
     CLI's `system/init` message, under a second after the turn starts, and
     writes it at once to `route_state` and to the AgentTask handle
     (`task_handle_state`/`team_worker_state.child_session_id`). Before
     2026-10-22 it learned the id only when the first turn ended, and the
     handle of a fresh child kept an empty id until its next wake, so a first
     turn cut off at any point could not be resumed and its handle stayed
     `launched` with no session.
   - **A turn whose transcript may not exist yet.** The CLI writes a turn's
     user row together with its first reply block, so between init and the
     first reply (a slow first response) the JSONL holds only
     `queue-operation` rows and `--resume` fails with "No conversation found".
     The snapshot lists such routes too (routes are never dropped for lacking
     a session id) and records the turn's input text (`inflight_prompt`) for
     every first turn and for a route with no session id at all (a fork
     reserved but still waiting for its child lock). On resume, a session
     whose JSONL has a user/assistant row is resumed with "continue" (the
     normal health recovery keeps its completed tool rounds); otherwise a
     fresh session gets a note carrying the original request. Older markers
     without the field still parse, and older readers ignore it.
   - Any other resume of such an unborn session (a later wake, an AgentTask
     resume) starts a fresh session instead of `--resume`
     (`SessionManager._session_is_unborn`, log `[session_resume]`).
6. Fork and AgentTask children get `emit_parent_callback` re-armed, so the
   waiting parent is notified when the resumed child finishes. (Unit-tested;
   not yet observed live — in the first live run the resumed children were
   stopped by `/stop_tree` before finishing; bead vault-u3b.71.)
7. **Late callbacks (vault-u3b.35).** After a maintenance restart or crash (a
   fresh marker or crash snapshot and no kill-switch sentinel), a restored
   child whose persisted status is still `launched`, that has no parent
   callback yet and whose parent is another route, *owes* its launching parent
   a callback (log: `[restore] parent callback owed`) **only if it was cut
   off by this outage** (vault-u3b.81): the previous daemon listed it in
   flight (`inflight_task_ids` in its maintenance marker or crash snapshot,
   i.e. its parent was still waiting), or it was launched after that file's
   `requested_at` (the snapshot's last 15 s). Historical `launched` rows left
   over from older outages are never owed, and no stored row is rewritten.
   Such a child was not resumed (for example it started within the snapshot's
   last 15 s, or the crash-loop guard skipped it). Its next run,
   including an inbox wake, keeps the original parent for that one run. When
   it finishes, the parent gets the normal completion callback as a reply to
   its original launch message (log: `delivering owed parent callback`). The
   debt is cleared when the wake starts, and the finished run persists a
   terminal status, so the callback is delivered at most once. A crash during
   that run keeps the debt, because the record is still `launched` with the
   original parent. Resumed children (step 6) and explicit `AgentTask` resumes
   clear the debt, since they call back anyway. A restored parent without a
   bot uses the primary bot for the callback.
   - **Not owed:** after a kill switch (plain restart, `supervisorctl`, or no
     fresh resume file at all), or when the parent was stopped (`/stop*`
     terminal request on the parent's record, or a stop pending on its route)
     or is gone. Those cases keep the old behaviour: no callback, nothing
     woken.
   - **Scope:** only records restored from the task-handle table are covered.
     A child without team/agent identity is woken only by a message in its
     own topic, which is not an AgentTask run and has no parent callback.
8. **Local-model routes** (`local-*`) start their resumes one at a time: the
   next local route starts once the previous resumed turn has had its first
   model response (its first non-error assistant message, i.e. the Spark has
   restored or prefilled the conversation; init, user and tool-result
   messages do not count), or has ended, or
   `OBS_MAINTENANCE_RESUME_LOCAL_MAX_WAIT_SECONDS` (default 300 s) after it
   started, whichever is first; `0` starts them back to back. So at most one
   resume's restore/prefill request is in flight at a time, unless one takes
   longer than the maximum wait (logged: `had no response after …s`). This is
   pacing, not admission control: it does not read the Sparks' queue, and a
   resumed agent's later requests share the lanes with everything else. No
   turn is cancelled. Log: `[maintenance_restart] local resume i/n started
   route=…`. (obs-113, 2026-12-10: the earlier rule, vault-u3b.86, waited for
   the whole resumed turn with a 6 h safety timeout, so one resumed supervisor
   turn held every other local route for hours: at the 2026-12-09 23:30Z
   restart three of ten local routes started 2.5 to 4.3 h late and the rest
   never did. That night the first resumed route's first assistant message
   came 2 min 19 s after its resume started, so a fixed 60 s timer would
   not have spread them.) **Hosted
   routes** start `OBS_MAINTENANCE_RESUME_STAGGER_SECONDS` apart (default 3 s).
   **Waiting routes survive the next restart (obs-113, obs-30).** Every entry
   of the consumed marker (one per route; a duplicate is logged and ignored)
   is registered as pending before the resume task is scheduled. Until a
   route's resume is handed to its turn, every later maintenance marker,
   crash snapshot and `/shutdown_autoresume` checkpoint carries that pending
   entry (session, original request, queued messages, crash count) in place
   of the live one, also while its resume notice is being sent; so a second
   restart or shutdown resumes it after the next start, and its parent gets
   no obs-105 "not resumed" notice. Each resume claims its route under the
   route lock before switching any session, and checks again after its
   notice: it is skipped (`already_busy`, `superseded_or_stopped`,
   `stopped_during_preparation`) when another turn holds the route, when a
   turn has started on it since the restart, or when it was stopped. A turn
   that starts on a waiting route (a message wake or a schedule; log
   `pending resume cleared: a turn started`) is handed what the resume would
   have carried: the restart note (with the cut-off turn's original request
   when there was no transcript yet) and the messages queued before the
   restart, put in front of that turn's own input. Until that turn's rows
   are in the transcript, snapshots keep carrying the saved messages (and
   original request) on the route, and a later turn on the route gets them
   again if the first one wrote nothing. `/stop`, `/stop all` and `AgentTaskStop`
   on a waiting route cancel its resume (log `pending resume cancelled by a
   stop`). Messages that arrive while a resume is being prepared are kept in
   any snapshot taken meanwhile, after the saved ones. A failed resume
   notice no longer costs the route its resume; an unexpected error releases
   the claim and sends the parent the skipped-resume notice.
   **Limits:** a crash snapshot is up to 15 s old, so a crash right after a
   turn starts can still resume it once more (bounded by the crash-loop
   guard below); and a route that crashes during resume preparation keeps
   its previous crash count.
   **Kept input of routes that are not resumed (vault-b22t.5, 2026-12-10).**
   Every marker, crash snapshot and `/shutdown_autoresume` checkpoint also
   lists, under `kept`, each route that is not resumed but holds queued input:
   notices held at a `/stop`, input kept on a task-stopped (latched) route,
   a stopped route still finishing its turn, input waiting on delivery backoff
   or transport drain, and the batch a running turn's runner owns until
   `query()` accepts it (resumed routes carry that batch in their own entry).
   On startup, before any resume, turn or snapshot, `kept` is put back on its
   route (log `kept input restored route=… items=N held=N latched=…`): held
   notices are held again, a latched route is latched again, and inbox notices
   are marked announced so the inbox poller does not announce the same teammate
   message again. No turn is started for it; it waits exactly as it would have
   without the restart (a person's message is delivered by the ordinary
   background delivery, held and latched input goes with the next input).
   Delivered input leaves the route, so a later restart cannot carry it twice.
   Guards against a second copy: while a maintenance restart is pending no idle
   delivery starts, and the marker is written again right before the exit, so
   input a running turn took in the last second is not listed; after startup
   the idle delivery and inbox poller wait until the resume step has put the
   kept input back (fails open after 120 s, logged); the crash snapshot is
   rewritten within 1 s (coalesced; `snapshot refreshed reason=… took_ms=…`)
   when queued input is handed to the model (`queue_delivered`) or a turn ends
   with input kept, and its writer logs `kept_routes=N` on its first write.
   A route the crash-loop guard (step 9) does not resume keeps its queued
   input, latched, so it waits for explicit new input; a `/stop` on a route still waiting for its
   resume keeps that resume's saved messages the same way. Limits: input that
   reaches an idle, stopped route without a turn end (a callback to a latched
   agent) is in the crash snapshot only at the next 15 s write, and a crash
   within about a second of a delivery can still hand it over once more; a
   snapshot taken while a `reset_session` run or an idle teammate wake is still
   starting its turn can miss the input it carries; a plain restart or a
   marker older than the resume window drops kept input, like the resume
   itself; an older daemon (rollback) ignores `kept`.
9. **Crash-loop guard:** a turn already crash-resumed
   `OBS_CRASH_RESUME_MAX_CONSECUTIVE` times in a row (default 2) is not resumed
   again, and the log says so. The count resets when the resumed turn ends.
10. **Outage messages (vault-u3b.35):** after a maintenance restart or a crash,
   unread inbox messages sent since the previous daemon was last alive (minus
   60 s of slack) stay unread and wake their agent. Older ones, and every
   message after a kill switch, are marked read as before.
11. **Orphaned CLIs (vault-u3b.66):** Claude CLIs (the Agent SDK's bundled
    `claude`) with parent PID 1 whose process-group leader is gone get
    SIGTERM, then SIGKILL 5 s later. `OBS_ORPHAN_CLI_REAP=0` turns this off.
    The wrapper now also terminates the rest of its process group when
    `telegram_main` dies on its own, so new orphans should not appear.
12. Trunk and user-facing chats that were mid-turn are resumed like any other
    busy route (supervisor decision 2026-09-25 21:14Z, bead `vault-u3b.41`).
    Use the plain restart or `/stop` if nothing should resume.

## A stop that really stops (vault-u3b.65)

`/stop`, `/stop_branch`, `/stop_tree`, `/stop all` (every running agent in every
tree since vault-maw0; `/stop chat` is the old whole-chat form), `/clear`, `/new` and
`AgentTaskStop` mark the running turn as stopped. While it is marked:

- If the CLI exits, OBS ends the turn. It no longer reconnects with "Resume the
  interrupted response", which is what resurrected a stopped router on
  2026-09-26.
- The route is left out of maintenance and crash snapshots.
- If the turn is still running `OBS_STOP_KILL_GRACE_SECONDS` after the stop
  (default 30 s; `0` disables), OBS SIGKILLs that agent's CLI process and
  every tool subprocess it started (not the process group, which is shared
  with the daemon). This covers
  CLIs stuck at 100 % CPU that ignore the interrupt (vault-u3b.76).

The mark is cleared when the route's next turn starts.

## Out-of-memory victim choice

Each Claude CLI child gets `oom_score_adj` 300 (`OBS_CLI_OOM_SCORE_ADJ`;
`0` disables). When the container hits its memory limit, the kernel then kills
one CLI, whose turn reconnects on its own. Before this it killed the cache
proxy, the largest single process, which restarted the whole daemon three
times on 2026-09-24/25 (vault-u3b.73).

## Diagnosing a restart you did not do

- `/workspace/runtime/logs/supervisord.log`: `exited: obs-telegram-prod (exit
  status N; not expected)`. A `supervisorctl stop/restart` also logs
  `stopped:` / `waiting for … to stop`.
- Daemon stderr (`/workspace/runtime/logs/obs-telegram-prod.stderr.log*`):
  `Cache proxy on port 28925 failed three health checks`, and the
  `[crash_resume]`, `[maintenance_restart]`, `[plain_restart]`,
  `[orphan_reaper]` and `[stop_escalation]` lines.
- Host kernel OOM kills: `ssh ubuntu-host 'sudo journalctl -k | grep "Killed
  process"'` (the host journal is in EDT).

## Limits and caveats

- A new mechanism only works once its code is live. The restart that deploys
  this version runs the *old* daemon's snapshot code; the new daemon consumes
  the old maintenance-marker format unchanged (tested against a marker written
  by `19ddec9`).
- The crash snapshot can be up to 15 s old. A turn that ended in those seconds
  is resumed once and told it may already have finished.
- Idle agents need nothing: they are restored and wake on their next message.
  Input waiting on them is carried by `kept` (startup step 8).
- An owed late callback (startup step 7) can arrive long after the parent
  moved on, because a child's record stays `launched` until a run of it
  finishes. That includes children cut off by earlier crashes: on the first
  start of this code, ~65 such prod records existed (2026-09-26 10:10Z,
  read-only count). It is delivered only if the child is woken again, and at
  most once. The parent then gets one extra "went idle" notice, which it can
  ignore. This follows the daemon's over-deliver policy for wakes.
- A turn killed mid-tool-call may have completed its side effect. The resume
  note says to verify first; residual duplicate-effect risk is low, not zero.
- Two daemons sharing one state directory would share these files. Only the
  supervised prod daemon should run against `/workspace/runtime/state`.
- **Rollback:** check out the previous main (`2996397`, bundle
  `/workspace/runtime/artifacts-large/obs-bundles/obs-main-2996397-20260926.bundle`)
  in `/workspace/obs`, put back the previous wrapper from
  `/workspace/runtime/bin/obs-telegram-prod-wrapper.sh.bak-e2-*` by atomic
  rename, then do a plain restart. The old daemon ignores `crash-resume.json`.

## Code and tests

- Module: `src/obs_agent/maintenance_restart.py` (marker format, consume,
  crash snapshot, kill-switch discard, orphan reaper, CLI).
- Daemon, in `src/obs_agent/telegram.py`: `TelegramBot.start_maintenance_resume`,
  `write_crash_snapshot`, `start_crash_snapshot_writer`,
  `request_maintenance_restart`, `request_plain_restart`, `handle_restart`,
  `request_shutdown`, `handle_shutdown`, `handle_shutdown_autoresume`,
  `_mark_stop_requested` / `_escalate_stop`, `_compute_outage_inbox_floor`,
  `_restored_record_owes_callback` / `_owed_callback_deliverable` (late
  callbacks, applied in `_restore_state_from_store` and
  `_start_idle_team_worker_wake`), `_collect_maintenance_entries`
  (`inflight_prompt`), and `_install_kill_switch_sigterm_handler`. No-reconnect-after-stop is in
  `src/obs_agent/runner.py`; the OOM score is in `src/obs_agent/session.py`.
- Wrapper source: `deploy/obs-telegram-prod-wrapper.sh`, installed as
  `/workspace/runtime/bin/obs-telegram-prod-wrapper.sh` by atomic rename.
- Tests: `tests/test_maintenance_restart.py`, `tests/test_crash_resume.py`,
  `tests/test_restore_late_callbacks.py` (late callbacks and session-id
  coverage),
  `tests/test_prod_wrapper.py` (fake daemon; never touches port 28925),
  `tests/test_shutdown.py` (mocked process control, durable restore, fake host recovery), and
  the fixture `tests/fixtures/maintenance-resume-19ddec9.json`.
