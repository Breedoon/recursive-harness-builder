# Cache proxy safety: why it breaks and the checklist for changing it

**Read this before you change the cache proxy or any code that builds or replays
conversation history.** It is easy to break, and when it breaks nothing fails:
the agents keep working while the bill quietly multiplies.

## The proxy is temporary: when it goes

The cache proxy is a sanctioned interim, not a permanent part of OBS. The OBS
Successor North Star says "the cache proxy goes", and the December 2026
architecture review settled how (vault: `Projects/Personal Projects/OBS
Platform/Architecture Review/2026-12-10 Architecture Map and Refactor Plan/`,
register C34; Decision Log A13–A15):

- Conversations born on obs-cli bypass the proxy once obs-cli shapes the whole
  request itself (billing block, cache markers, TTL, effort and `max_tokens`
  pins, media floor, reminders) and the paired live cache gate passes on both
  providers without the proxy (binary track B3).
- Conversations born on Claude Code 2.1.59 stay on it and on the proxy, and are
  not moved while their cache is warm. When the pinned binary is deleted (B4),
  each remaining one moves at a point where its cache has already expired, or
  pays the one miss A14 accepts if it must move warm.
- The proxy is deleted when no conversation uses it.

Until then this checklist applies in full. A repair step that raises still sends
the request unrepaired ("sending as-is"); since obs-117 it also writes a row to
`as-is.jsonl` beside `usage.jsonl` and `norm.as_is` in the request index, which
the vault's daily check round counts. It never fails the request.

## Why it is fragile (two-minute version)

A few terms, used throughout:

- **Prefix.** Every API request is read in a fixed order: tool list, then system
  prompt, then the conversation messages. The *prefix* is everything that an
  earlier request and a later request have in common from the very start.
- **Cache read.** The API keeps recent prefixes for a while (5 minutes for Haiku,
  1 hour for the fleet's main models). A later request that starts with exactly
  the same bytes is charged a small fraction for that part. That cheap part is
  the *cache read*.
- **Breakpoint.** A `cache_control` marker in the request that tells the API where
  to save a prefix. A request with no breakpoint in its messages saves nothing new.
- **Re-billed / a break.** If even one byte of earlier history, the system prompt,
  the tool list or a request setting differs from the previous request, the cache
  read stops at that byte and everything after it is paid again at full price.
  We call that a *break*. A long agent conversation is 100k-400k tokens, so one
  break costs as much as dozens of normal turns.

The cache proxy (`src/cache_proxy.py`, port 28925 in production) sits between
every agent and the API. It rewrites requests so that the same conversation
produces the same bytes whether it is running live, resumed after a wake or a
restart, or forked into a child agent. Those three paths build the request in
different ways (live state vs. the session's saved JSONL file), so the proxy's
rewrites are what keeps them identical. Any change to those rewrites, or to the
code that saves, picks or copies JSONL history, can silently break that.

**Unit tests are not enough.** Between 2026-10-08 and 2026-10-12 we found these
real break mechanisms in live traffic; none was caught by a unit test:

1. A reminder-only text block that carried the only message breakpoint was
   dropped, so requests saved nothing (fixed: the breakpoint now moves).
2. The CLI's billing placeholder (pattern `cch=0{5}`) inside a message got a
   new random value every request (fixed: `restore_cch_placeholder`).
3. A boundary marker line the CLI sometimes inserts into the system prompt
   (fixed: removed by `normalize_dynamic_boundary`).
4. Recoveries forked from the middle of a message (fixed in `jsonl_health`).
5. Parallel tool results lost when forking (fixed in `jsonl_fork`).
6. On resume, a tool result with leading spaces differed from the live form,
   because the CLI trims it live but the JSONL keeps the spaces (fixed
   2026-10-12: always trim). Lesson: the old code trimmed only when it had
   also removed a reminder, and reminders exist only in the live form. Any
   rewrite that happens only when live-only content is present makes the live
   and replayed forms differ; make every canonicalization unconditional.
7. A server-side feature refresh flips one system-prompt section and the
   `context_management` setting in the middle of conversations (fixed
   2026-10-12: kept as first seen per conversation, `pin_volatile_config`).
8. On the GPT route our own metadata rewrite gave the whole fleet ONE provider
   cache key (fixed 2026-10-12: one key per conversation,
   `assign_conversation_cache_key`).
9. An MCP server that starts (or stops) supplying instructions adds (or
   removes) the CLI's `# MCP Server Instructions` system section, which the
   CLI rebuilds in every process from the servers connected there. On
   2026-10-16 04:10Z the remote exa server began returning instructions and
   about 11 live Opus sessions re-billed ~3.7M tokens (fixed 2026-10-16: added
   to `VOLATILE_SYSTEM_SECTIONS`, kept as first seen per conversation; bead
   `ops-30`).
10. A mid-session API-error row the session had already recovered from made
   every later row a "poison descendant", because the real CLI chains the next
   row to the synthetic error row; a run-start recovery then rolled a route
   back about 5 days (fixed 2026-10-17, vault-1bc2: only an error row with no
   complete real answer after it on its chain poisons its descendants; session
   heads the old rule pinned before such a row are treated as stale at run-start
   recovery; live scenario `recovered_poison` (Claude route) proves the kept
   continuation. `resumed_poison` (both routes) proves request bytes only: the
   real CLI ignores its hand-injected rows on resume, so they never reach the
   model (bead vault-02qw); the kept continuation through the Telegram entry
   point was proven live on 2026-10-17 with CLI-written rows).
11. The CLI picks the breakpoint TTL (`ttl: "1h"` vs the 5m default) once per
   process: CLI 2.1.59 sends 1h only when the OAuth subscriber's `sdk` query
   source is in the GrowthBook allowlist `tengu_prompt_cache_1h_config`, read
   from the cached features in the shared `~/.claude.json` and latched for the
   process's life. That file is bind-mounted, so CLI writes fall back to a
   non-atomic rewrite and other processes can read it torn or reset; a process
   that starts at that moment runs every request at 5m. A 1h request cannot
   read 5m entries, so the conversation's next process (usually after a
   restart) re-billed its whole prefix on a pure byte append (2026-10-20 08:10Z,
   ~0.72M; 3-5 such flips per day on 10-18..10-20). Deterministic CLI repro:
   with the cached feature present the first request is 1h, without it (or
   with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) it is 5m (obs-15 E8
   artifacts, `repro2.py`). Fixed 2026-10-20 (vault-h6yt, `pin_cache_ttl`): a
   conversation sent at 1h stays 1h; a warm 5m conversation stays 5m until it
   idles past the 5m entry life. Live scenarios `ttl_flip` / `ttl_flip_down`.
   Never "fix" this by upgrading Claude Code (Daniel's standing decision).
12. The CLI's media cap. CLI 2.1.59 sends at most 100 image/document blocks
   per request (constant `gFI=100`, function `LS9` in its query path: it
   counts top-level and tool_result-nested media in every message and drops
   the oldest beyond 100; the JSONL keeps them all). Past 100, every request
   that adds an image drops one more old one, so an early message changes and
   the conversation is re-billed on every such request (2026-10-24 06:04-06:22Z:
   one PDF-review agent, 42 breaks, 15.9M tokens; bead `obs-51`). The API's own
   limit is higher for 1M-context models (probe 2026-10-25: `claude-opus-5-5`
   accepts 600 images and refuses 601, `claude-haiku-4-5` refuses 101), but
   raising the CLI constant would only move the cliff and meet the 32 MB request
   limit at about 450 page images. Fixed 2026-10-25 (`pin_media_floor`): while a
   request carries 100 media, a per-conversation floor above the CLI's eviction
   front removes every media block before it (image-only results become one
   fixed placeholder, whoever removed the image), and moves about 50 media at a
   time, so the conversation is re-billed once per ~50 new images. Whole
   messages are cut, at most ~50 media beyond the CLI's own eviction; when the
   front message alone holds more than 50 media no floor is set (V1 finding: a
   100-image parallel round would otherwise be dropped whole). Floors are
   stored per front with a fingerprint of the whole history before them
   (media, markers and emptied results left out): a resume, recovery or fork
   from an earlier point reuses the floor in force there, a history that
   differs before a floor never uses it, and a stored floor is reused only
   before the newest message and where it cuts at most 50 of the request's
   media (V1 findings: an early fork reused its parent's later floor and lost
   all 100 images). Live scenario
   `image_cap`. In that harness a prompt request never reads the previous
   request's entry, only the one before it (ratio ~0.985 in every run, old and
   new proxy), so the request right after the floor first appears or moves can
   re-bill once more; the scenario judges the pairs after it.

Not a mechanism (checked 2026-10-16, bead `vault-1r7n.9`): the "Continue from
where you left off." block the CLI adds to the last user message when a fork or
recovery ends on a tool result. Anthropic caches by block prefix, so adding a
block after cached ones costs nothing (live A/B below, under the
`recovery_multi` shape). On the GPT route the block comes after the shared
prefix too; the short GPT fork reads seen in production also happen on pure
appends (the parent's own request just before one fork read 135k of 177k), and
the fork-vs-parent ratio compares against a parent request that already holds
content the fork never had, which makes forks look worse than they are.

## When this checklist applies

Any change to one of these (each carries a `CACHE-PREFIX WARNING` comment;
`grep -rn "CACHE-PREFIX" src scripts deploy` lists them all):

- `src/cache_proxy.py` — anything in the request pipeline: the normalizers in
  `normalize_request`, `pin_volatile_config`, `assign_conversation_cache_key`,
  `pin_effort`, `restore_cch_placeholder`, tool-schema edits, the final
  re-serialization in the request handler.
- `src/obs_agent/jsonl_fork.py`, `jsonl_health.py`, `jsonl_replay.py` — how
  forks and recoveries pick and copy history.
- `src/obs_agent/session.py` (resume/reconnect, poisoned-session recovery),
  `telegram.py` (route recovery, wakes, AgentTask fork children),
  `runner.py` (queued messages), `prompt.py`, `hooks.py`, `lineage.py`,
  `effort.py`, `config.py`, `runtime_env.py`.
- Upgrading the bundled Claude Code CLI (mechanisms 3 and 7 came from the CLI).
- Upgrading or reconfiguring CLIProxyAPI (`/workspace/runtime/cliproxy`).
- `deploy/obs-telegram-prod-wrapper.sh` and `cache_proxy_lifecycle.py` (how the
  proxy is started and restarted).

## The checklist

0. **Do not poison your own session, and do not leak secrets.**
   - Never put the billing placeholder (`cch=` followed by five zeros) into your
     context, a file, a prompt or a commit message. If it shows up unredacted
     in your context, start a fresh session.
   - Proxy work means reading logs and process environments that also hold
     real credentials: Telegram bot tokens, the userbot session string, API
     keys, OAuth tokens. Never print them into your context or copy them
     anywhere.
   - Pipe everything you read through the ready-made filter, which hides both:
     ```text
     <command> | scripts/redact.sh
     tr '\0' '\n' < /proc/<pid>/environ | scripts/redact.sh    # process env
     ```
     It replaces the placeholder, `KEY=value` pairs whose name looks secret
     (`*TOKEN*`, `*KEY*`, `*SECRET*`, `*SESSION*`, `*AUTH*`, `*PASSWORD*`, ...),
     `Bearer` tokens, secret-named JSON fields, known token shapes and long
     opaque strings. It is best-effort: prefer printing only variable *names*
     (`... | cut -d= -f1`) when names are all you need.
   - **Stored request bodies are NOT free of the billing placeholder.** The
     request log redacts secrets, but a stored `.pre`/`.wire` body keeps the
     placeholder exactly as sent whenever the conversation contained it: every
     `cch_collision` test session does (that is what it tests), and so does any
     agent session that read it unfiltered. So `zcat` a stored body, or quote
     `prefix_diff.py` output, only through `scripts/redact.sh`.
   - **Redact what you read, never the log itself.** Never edit, rewrite or
     "clean" files under `/workspace/runtime/logs/cache-proxy/requests`: they are
     the raw evidence `prefix_diff.py` compares, and an edited body shows a
     break that never happened. Redaction happens only on the way to your
     screen. (On 2026-10-12 the 26 stored files of 13 requests of session
     `2cd7c4a3` in `requests/2026-10-12/` were edited after capture; they no
     longer match what was sent, so do not `prefix_diff` them. The request ids
     are listed in bead `vault-1r7n.14`.)
   - What the tools themselves output: apart from the placeholder case above,
     the stored request log keeps secret-redacted copies, so `prefix_diff.py`
     and the runner's diff snippets come from secret-redacted bodies. `cache_regression.py`
     prints and saves request ids, session ids, statuses, cache ratios and diff
     snippets; it never prints the OAuth token the direct-probe scenarios send.
     Its per-scenario `.txt` files also keep the harness's stderr, which is not
     filtered, so run them through `scripts/redact.sh` before quoting them.
   - CLIProxyAPI's own `API REQUEST`/`API RESPONSE` logs can contain unredacted
     upstream credentials and account identifiers. Match them to the original incoming
     wire SHA-256, not just timestamps, and derive equality/numeric summaries locally.
     Never copy secret header values or credential hashes into reports. Equality of
     sanitized cache-proxy headers alone is not proof of upstream account/auth equality.
     Actual translated input-prefix/key/header equality plus response usage can locate a
     miss beyond the translation boundary without proving the provider's internal reason.
1. **Know the mechanism from real bytes.** If you are fixing a miss, find it in
   the request log (`/workspace/runtime/logs/cache-proxy/requests`) and run
   `.venv/bin/python scripts/prefix_diff.py <earlier req id> <later req id>`
   (or `--prev-any <req id>` for forks and recoveries). It prints the first
   byte where the two requests stop matching. Fix that, not a guess.
2. **Make a live scenario fail first.** Add or extend a scenario in
   `scripts/prefix_repro.py` that reproduces the mechanism and FAILS on the
   current code.
3. **Test on a scratch proxy, never first on production.** Start one from your
   working tree on a spare port with its own log dir:
   ```text
   PYTHONPATH=/workspace/obs/src CACHE_PROXY_LOG_DIR=/workspace/runtime/cache-proxy-scratch/new \
   CACHE_PROXY_REQUEST_LOG=1 CACHE_PROXY_IDLE_EXIT_SECONDS=1800 .venv/bin/python src/cache_proxy.py 28942
   .venv/bin/python scripts/cache_regression.py --base-url http://127.0.0.1:28942 \
       --log-dir /workspace/runtime/cache-proxy-scratch/new/requests
   ```
   (`--log-dir` must be the `requests` subdirectory, or the runner finds no
   rows.) An OBS Codex shell may inherit its routing dummy API key: run the harness
   with `env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN` so Claude scenarios use
   their stored OAuth credentials (an auth-only failure is not cache evidence).
   The full dual-route suite can exceed a ten-minute tool deadline; run it detached
   with persistent output if necessary. Partial results without a final `gate.json`
   are not a completed gate. Independent fresh harness conversations seed a nonce in
   their FIRST user message: cache identity is model-plus-first-message, not the raw
   SDK session UUID. Resume, recovery and fork keep that copied first nonce unchanged;
   never regenerate it per turn/child or put it in tools/system. This isolates unrelated
   tests' cache/pin contexts; it is not a claim that a nonce explains an earlier provider
   miss, nor permission to relax any threshold or failure-shape rule.
   Always give a scratch or test proxy its own `CACHE_PROXY_LOG_DIR`:
   agent shells inherit the production value from the OBS daemon, and on
   2026-10-12 test proxies that did not override it wrote about 320 rows into
   the production `usage.jsonl` and the production `effort-pins.json` (unit
   tests now use `isolated_proxy_env()` in `tests/conftest_cache_proxy.py`).
   `CACHE_PROXY_IDLE_EXIT_SECONDS=1800` makes the scratch proxy exit by itself
   after 30 idle minutes (57 forgotten scratch proxies were found on 2026-10-16);
   never set it for 28925/28931. Stop scratch proxies by their PID, not with `pkill -f <pattern>` or a
   `pgrep -f` wait loop: the pattern also matches your own shell command, which
   then kills itself or waits forever. To compare with the old code, start the committed version on another
   port: `git show HEAD:src/cache_proxy.py > /workspace/runtime/cache-proxy-scratch/old.py`.
   Required result: `RESULT: PASS` on both routes, and your new scenario FAILs
   on the old code and PASSes on the new.
4. **The gate enforces steps 3-5 (vault-3px5).** `python -m obs_agent.maintenance_restart`,
   Telegram `/restart` and a push to `main` (pre-push hook: `scripts/cache_gate.py install-hook`)
   refuse to go ahead when cache-sensitive files changed since the running code
   (`/workspace/runtime/state/obs-running-code.json`, written by telegram_main at start) and no
   `gate.json` from `scripts/cache_regression.py` shows `PASS` on both routes, full scenario set,
   for exactly this code (HEAD + uncommitted-change hash, the proxy under test having loaded this
   `src/cache_proxy.py`). Sensitive = files with a `CACHE-PREFIX` marker plus `tools.py`,
   `pyproject.toml`, `uv.lock` and the CLIProxyAPI binary/config. When the target has an external
   CLIProxyAPI digest the report must contain exactly that digest; a missing/null legacy
   value is inconclusive, not a match. The comparison is symmetric: removing previously
   tested external files also invalidates their old report. Check any time with
   `.venv/bin/python scripts/cache_gate.py check`. Emergency override:
   `--skip-cache-gate "<reason>"`, `/restart skip-cache-gate <reason>` or
   `OBS_CACHE_GATE_SKIP=<reason> git push`; every bypass (and every plain restart that skipped a
   failing gate) is appended to `/workspace/runtime/state/cache-gate-bypass.jsonl`. The kill
   switch still stops unconditionally. **Every Supervisor start, including crash/watchdog and
   plain starts, now selects admitted source bytes before importing the daemon** (`vault-nsha`):
   `obs_agent.cache_launch` admits a matching full two-provider report or unchanged sensitive
   bytes relative to its previous admitted snapshot, otherwise selects that verified snapshot.
   Sensitive comparison includes markers in both old and new files (removing a marker cannot
   hide a change). It never resets or edits the working checkout. Decisions and rejected
   candidate identities go to `state/obs-admitted-releases/launches.jsonl`; the pointer is
   `current.json`. If no usable snapshot exists, it records an `emergency-current` bypass and
   starts current code rather than deliberately keeping OBS down. Corrupt snapshots and a
   changed external CLIProxyAPI identity are not presented as safe fallback. External
   CLIProxyAPI processes, credentials and the shared venv are not rolled back by source selection.
   Explicit CLI/Telegram maintenance overrides match the complete candidate identity for
   five minutes; their snapshots do not replace the last gated baseline. A push override or
   plain restart is not deployment approval. Install the controller and seed a genuinely
   gated snapshot **before installing the new wrapper**; see `docs/maintenance-restart.md`.
   Dry-run (read-only): `.venv/bin/python -m obs_agent.cache_launch --dry-run`.
5. **Commit, push, deploy with the maintenance restart only:**
   `/workspace/obs/.venv/bin/python -m obs_agent.maintenance_restart`
   (running agents resume by themselves). Then confirm the live proxy loaded
   your code: `curl -s 127.0.0.1:28925/health` → `source_sha256` must equal
   `git show HEAD:src/cache_proxy.py | sha256sum`. A comment-only commit to
   `cache_proxy.py` also changes that hash, so do a maintenance restart after it
   too, or the identity check (and the runner's first line) will report a
   mismatch.
6. **Run the live check on production:** `.venv/bin/python scripts/cache_regression.py`.
   It must say `RESULT: PASS`. Write down the output directory (it keeps every
   request id).
7. **Watch real traffic for at least 1-2 hours.**
   ```text
   .venv/bin/python scripts/cache_tally.py --since <deploy time UTC> \
       --exclude-sessions <runner out dir>/harness_sessions.txt --breaks-out breaks.jsonl
   ```
   Compare with the same window before the change, separately for Claude
   ("anthropic") and GPT ("cli-proxy"). Explain every break in `breaks.jsonl`
   with `prefix_diff.py`. Light traffic proves little — say so rather than
   claiming an improvement.
8. **Record it**: commit message or note with the runner output dir, the request
   ids of any FAIL you fixed, and the tally numbers.

**Rollback:** `git revert <commit>`, push, maintenance restart, re-run step 6.

### How to read the runner's result

- `PASS` — every request pair was a pure append with at least 95% cache read.
- `FAIL` — a cache regression (or a scenario crashed without any provider
  error). The line shows the bad pairs; run `prefix_diff.py` on them.
  One known FAIL shape is not caused by a proxy change and are usually
  intermittent, so rerun that one scenario before concluding:
  - class `append` on the GPT route with ratio 0, or with ratio exactly 0.835
    (the one observed partial read, an exact point and not a band): our bytes
    were a perfect prefix but the provider read nothing, or less than the full
    prefix, from cache. Ratio 0 was
    seen 2026-10-12 (`codex boundary_marker`), 2026-10-15 (`codex cch_collision`)
    and 2026-10-16 (`codex reminder_block`, `prefix_diff.py`: pure append). The
    only partial read in a gate run so far is 0.835 on 2026-10-15 (`codex
    boundary_marker`, cached 15104 of 18089 tokens). Investigated 2026-10-16
    (bead `ops-1.11.2`): its bodies are kept in
    `/workspace/runtime/cache-proxy-scratch/s6/requests/2026-10-15/`;
    `prefix_diff.py --part wire` on pair `…000267-b0f948b2` → `…000268-b0f948b2`
    says pure `append`, and all four requests of the session carry the same
    `metadata.user_id` session part, so the provider cache key was unchanged.
    15104 is a cross-conversation cached length: it is also the first-request
    read of other, differently keyed conversations (scratch `eb93ae38`,
    `f524dffc`; nine production sessions 2026-10-09 to 10-13), and a second
    pure-append 15104 read (0.8272, production `…000305-42e4a8cb`, 2026-10-12,
    before per-conversation keys) shows the same thing. So the provider served
    a shorter shared-prefix entry; our bytes and key were intact. Two
    pure-append observations, both at cache read 15104, are not enough for a
    band, so the row stays one exact point. Each passed on rerun. Every other partial ratio is NOT accepted: a byte-intact
    but intermittent cache-key regression on our side (`prompt_cache_key`,
    `cache_proxy.py`) would look exactly like a partial GPT append and could pass
    after one lucky rerun, so no band is accepted without evidence. The same class on the Claude route is not this
    shape: there a short read can mean a misplaced cache breakpoint, which is
    ours.
  Any other class (`history-changed`, `system-changed`, `config-changed`,
  `tools-changed`, missing breakpoint), any other ratio, a different
  scenario for the second shape, or a FAIL with no recorded bad pairs is a
  real regression until proven otherwise.

  Known-shape table: the cache gate (`src/obs_agent/cache_gate.py`,
  `KNOWN_INTERMITTENT_SHAPES`, ratio bounds inclusive) accepts a full run with a
  FAIL only when every bad pair of that FAIL matches one of these rows exactly
  AND the later reruns of that scenario for the same code satisfy the rerun
  rule below:
  - GPT route, any scenario, class `append`, ratio 0.0 to 0.0 (exactly 0).
  - GPT route, any scenario, class `append`, ratio 0.835 to 0.835 (exactly 0.835).
  `PROVIDER-ERROR` and `SKIPPED` scenarios (no cache verdict) are also
  accepted under the rerun rule.
  Rerun rule: the gate reads every later same-code rerun of the scenario in
  time order and skips `PROVIDER-ERROR` and `SKIPPED` reruns (no verdict). It
  refuses if any rerun FAILs after a passing rerun; if more than one rerun
  FAILs before the first pass (at most one rerun may fail); or if a failed
  rerun is not itself a documented
  shape (a rerun FAIL with no bad pairs counts as undocumented). After any FAIL
  (the full run's or a rerun's) the scenario must then pass two times in a row
  (`RERUN_PASSES_AFTER_FAIL`, `RERUN_FAILS_ALLOWED`); a full run whose only
  problem was `PROVIDER-ERROR`/`SKIPPED` needs one passing rerun. Why: until
  2026-10-16 any single passing rerun accepted the FAIL and failed reruns were
  ignored, so on `2a1eb44` a `recovery_multi` FAIL (0.9241) whose first rerun
  FAILed again passed on the second rerun (bead `ops-1.11.3`); a flaky
  regression of ours could pass after enough retries. "No FAIL after a pass"
  makes retrying-until-green impossible, and two passes after a failure cut a
  lucky single pass of a 50%-flaky regression to 25%; for a known intermittent
  shape it costs one extra single-scenario rerun. A blocked code identity
  needs a fresh full run, or a fix. The report's top-level `providers` must
  list both routes as actually run. Changing a row needs evidence here and the
  same change in the gate; `tests/test_cache_gate.py` checks they agree.
  History: OBS `28cfbe3` (2026-10-15) first let the gate accept any rerun-passed
  FAIL; it accepted the 0.835 append above although this list then documented
  only ratio 0. OBS `5f94fbc` (2026-10-16) narrowed acceptance to a shape table
  but widened the GPT row to "below 0.95" on that single observation; the branch
  D verifier judged that a relaxation beyond the evidence, and the row was
  narrowed to ratio 0 plus the single observed point 0.835 (vault-3px5).
- `recovery_multi` runs on Sonnet, not the harness's Haiku (`SCENARIO_MODELS` in the
  runner), and has no accepted low ratio. With Haiku it failed on and off
  (0.85-0.95, `tail-block-append`): Haiku drops the thinking of earlier turns once
  a plain user message follows a tool round, so the read stops there. Whether a run
  hit that depended on where the harness's kill landed (25 December 2026: 5 of 8
  runs failed, on the live code too). The API does that, not OBS. Models that keep
  earlier thinking read 0.9999 on the same shape, and no real conversation broke
  that day outside test runs (obs-145).
- `PROVIDER-ERROR` — the scenario failed or timed out while the upstream API
  returned 5xx errors. Usually provider overload, not our code. It is not a
  pass: rerun that route later.
- `SKIPPED` — after two provider errors in a row on one route the runner stops
  that route instead of wasting time (`--max-provider-errors`). Tested on
  2026-10-12 against a scratch proxy whose GPT upstream was a stub that always
  returned 502: two scenarios came back `PROVIDER-ERROR`, the next two
  `SKIPPED`, and the runner exited with 2.
- Exit code 0 = all PASS, 1 = some FAIL, 2 = inconclusive (provider errors or
  skips, no FAIL).

## Special cases

- **External MCP tool snapshots (vault-ogfwp).** On 25 December, an Exa
  description change and optional argument changed `tools[13]`; the next
  request of a warm Claude conversation read zero cached tokens. The legacy
  proxy freezes external MCP definitions and the two resource wrappers that
  the CLI adds or removes with remote resource support. Other built-ins and
  the OBS SDK server stay live. The snapshot is keyed by the actual CLI
  session UUID and includes an empty external list.
  The DB lives at `CACHE_PROXY_LOG_DIR/remote-tools/snapshots.sqlite3` and is
  not part of the evictable request log. Keep it with session state across
  restarts and preserve JSONL fork provenance. Forks/recoveries with copied
  history inherit the source snapshot; a checkpoint reset or fresh session
  with no source takes the current list. Moving a JSONL to another host alone
  does not move its legacy snapshot. The new binary is designed to put the
  tool list in the first transcript row instead.
  - **Rollout:** Leave request logging on and preserve the existing log path.
    A conversation without a snapshot takes its latest successful tool-bearing
    pre-start capture when one is available in the prior two hours. That protects
    the shape actually cached; using an older original shape could cause a miss.
    If evidence was evicted, never captured or redacted in a tool definition,
    the session still resumes with its first observed list. Tool-less helpers
    and recognized compaction calls never seed or update a snapshot.
    `norm.remote_tools` distinguishes `legacy-warm`, `inherited`, `recorded-without-prior` and
    ordinary pins; read `norm.as_is` for persistence errors. This does not
    repair an already-changed cache or make a provider report a hit.
  - **Calls:** Removed/renamed tools stay visible in the cached prefix but the
    CLI reports them unavailable; it never substitutes a replacement. A known
    incompatible input schema is rejected as a tool result with a reason; a
    proven optional addition to a closed schema can continue serving old calls.
    If OBS cannot read an existing snapshot, that call gets a retryable error
    instead of executing without the contract check.
    A change not advertised by the server can only be caught by the call's own
    server response. A fresh conversation can see and call the new list.
  - **Checks:** `scripts/cache_regression.py remote_tools` drives a real HTTP
    MCP re-list in one process, resume, fork, return to parent and a fresh ID on
    both providers. The full runner includes it automatically. The targeted
    offline `tests/test_remote_tool_cache.py` checks ten independent live request
    paths, an actual proxy restart, the warm rollout, and the real CLI's tool
    error and continuation. A wire difference is a failure even if GPT happens
    to report a high raw read for a shared portion.
- **Model aliases (2026-12-23).** A route stores an alias (`opus`, `terra`) and it
  resolves to the newest version only when a session starts. Every later build of the
  same conversation (resume, restart, reconnect, recovery fork, a reply that brings back
  an older session, a fork's copied history) must run the version recorded for that
  session id in `session_model` (`obs_agent.session.session_model`, transcript fallback).
  A change to how `effective_model`, `set_session_id`, `_activate_route_session`, the
  restore seeding or fork model choice works needs the full checklist: a different
  version for the same history re-bills it silently.
- **After any CLIProxyAPI upgrade or config change** run
  `.venv/bin/python scripts/cliproxy_cache_key_probe.py`. It checks that each
  conversation still gets its own GPT cache key (mechanism 8). Then run
  `scripts/cache_regression.py --providers codex`.
- **A new system-prompt section starts flipping mid-conversation** (look for
  `system-changed` breaks in the tally plus `prefix_diff.py`): add its heading to
  `VOLATILE_SYSTEM_SECTIONS` in `src/cache_proxy.py` and extend the
  `volatile_flip` scenario.
- **Claude Code CLI upgrade:** run the full checklist from step 3; CLI changes
  caused two of the mechanisms above.
- **The wake test with a long gap** (`scripts/prefix_repro.py resume_new_proc
  --gap 330`, not part of the default runner because it takes 6 minutes) needs
  1-hour cache entries. The CLI writes them only when its feature-flag service
  (GrowthBook) is on, because the 1-hour setting is a server flag
  (`tengu_prompt_cache_1h_config`); `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`
  turns that service off and leaves only 5-minute entries. Since commit
  86a1672 the wake scenario turns it back on; check that the first requests'
  usage shows `ephemeral_1h_input_tokens > 0`. If only 5-minute entries were
  written, a zero read after the gap is expiry, not a prefix break. The same
  applies to the fleet: never set that variable for production agents.
- **Refusal rows and the replay epoch (obs-97).** A Usage Policy refusal (or any
  other API error) leaves a `<synthetic>` row mid-session. Before obs-97 the
  replay preparer (`jsonl_replay.prepare_session_replay`) froze the whole history
  before such a row. The CLI's chain-only reader then dropped the off-chain
  siblings of every earlier parallel tool batch on the first new-process resume
  or fork. That caused a full miss, and on thinking-heavy conversations it also
  lost the prior-turn thinking, which is billed only from the cache (2026-11-25
  `b53f19ab`: 692k → 434k). Rows timestamped at or after
  `OBS_REPLAY_REFUSAL_REPAIR_SINCE` (ISO 8601 with a timezone; unset or
  unparsable = old behaviour) are relinked across.
  - **At deploy:** set it in the production supervisor environment to the instant
    the new OBS process starts.
  - **After any fallback or rollback to an older release:** reset it to the
    instant the new code starts again. Sessions with refusals while the older code
    ran were resumed under the old policy.
  - **Accepted cost:** an older process still running at the epoch, or a
    fallback, costs at most one miss per affected session.
  - **Live check:** `scripts/prefix_repro.py refusal_parallel_resume` sets its own
    epoch. `PREFIX_REPRO_REFUSAL_REPAIR_OFF=1` shows the unfixed FAIL.
- **Every request is logged** with what the proxy did to it (`norm.*` fields in
  the request index: `ws_trimmed`, `volatile_pin`, `cache_key`,
  `dynamic_boundary`, plus `proxy_source`, the hash of the loaded code). The
  request log is capped at 60 GB, about 20 days of fleet traffic at the
  2026-10-12 rate of about 3 GB a day.

## Accepted side effects of the 2026-10-12 design

These are deliberate tradeoffs. Re-decide them if they start to hurt.

- **Two conversations with the same first message are treated as one.** The
  variant pin (`pin_volatile_config`) and the GPT cache key
  (`assign_conversation_cache_key`) are keyed on the model plus the first
  message. This is what lets resumes, wakes, restarts and forks share them.
  The cost: separate conversations that start with an identical first
  message share one pin and one GPT key. Examples are a recurring scheduled
  prompt or identical helper prompts.
  - Sharing a GPT key is harmless: they would share a cache prefix anyway.
  - Sharing a pin means a recurring prompt keeps the system-prompt variant it
    was first seen with for as long as it keeps running. The pin expires only
    after 2 days without use, so a prompt that runs every day may never pick
    up a newer variant.
  - Accepted because the pinned section ("# Output efficiency") only changes
    the model's answer style, while a flip re-bills the whole conversation.
- **A newly appearing `context_management` setting is removed for pinned
  conversations.** If the server starts sending it (a "clear old thinking"
  edit) in the middle of a conversation that began without it, the proxy
  removes it for the rest of that conversation. Old thinking blocks are then
  kept rather than cleared, so long conversations may grow a little faster
  toward compaction. If it disappears, it is restored, but only when thinking
  is enabled.
- **Only two system sections are pinned.** `"# Output efficiency"` and, since
  2026-10-16, `"# MCP Server Instructions"`, the only ones seen flipping. Any
  other section that starts flipping is not covered until it is added to
  `VOLATILE_SYSTEM_SECTIONS`. A heading added later is recorded for existing
  conversations on their next request, as they are, so adding one re-bills
  nothing.
- **MCP instructions stay as first seen per conversation.** A conversation
  that began before a server supplied instructions does not see them until it
  ends (or its pin expires); one that began with them keeps them even in a
  process where that server failed to connect. New conversations get the
  current text. A server whose instructions contain a line starting with `# `
  ends the matched section early, so such a flip is only partly pinned.
- **Why these sections flip is a hypothesis.** It comes from reading the
  bundled CLI, not from observing the mechanism end to end. The guess: a
  server feature flag (`tengu_swann_brevity`) is cached in the fleet's shared
  `~/.claude.json` and refreshed every few hours, so one process's refresh
  changes it for every running agent. The pin works whatever the cause.
- **The breakpoint TTL is pinned per conversation (2026-10-20, vault-h6yt).**
  Once a conversation has been sent at 1h, `pin_cache_ttl` upgrades later 5m
  requests to 1h. That also overrides the CLI's own 5m choice when it is
  paying overage, for those conversations (1h writes cost more than 5m
  writes; accepted, because a flip re-bills the whole prefix). The pin is keyed
  like the other pins (model plus first message), so same-first-message
  conversations share it. Tool-less side calls are never pinned.
- **Past 100 images the model sees the newest 50-100, not 100 (2026-10-25,
  obs-51).** `pin_media_floor` removes up to about 50 more old images than the
  CLI itself would, so that the prefix changes once per ~50 new images instead
  of on every image. An agent that needs an old image back has to read the file
  again. Floors are kept per conversation (model plus first message without
  media) and per CLI eviction front, so forks and recoveries from an earlier
  point get the floor that was in force there; two live conversations with the
  same first message share the list, and one that is further ahead can move
  the other's floor (one extra re-bill). Anthropic route only. A whole window
  of 100 images inside the newest message is sent as the CLI built it.

## More detail

- The vault write-up of the 2026-10-12 investigation and the current
  architecture: `Projects/Personal Projects/OBS Platform/Cache Prefix Stability/Caching Long-Term Fix.md`
  in the OBS vault.
- `docs/configuration.md` "Request log"; `docs/inflight-message-delivery.md` (why
  live-only hook context is stripped rather than kept).
