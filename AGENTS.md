# Notes for agents working on this repository

This repo is the code of the vault project **OBS Platform**. Its goals, priorities, decisions and architecture live in the vault. Start with [VAULT-PROJECT.md](VAULT-PROJECT.md).

## The cache proxy is easy to break — read this first

Every agent request goes through `src/cache_proxy.py`. Prompt caching only
works if each request starts with exactly the same bytes as the previous one.
A change to the proxy, or to any code that saves, picks, copies or replays
conversation history (`jsonl_fork`, `jsonl_health`, `jsonl_replay`, session
resume, Telegram recovery/wakes/fork children, queued messages, prompts, hooks,
effort, model config), can break that **silently**: no error, no failing unit
test, just every conversation re-billed in full on every request.

Before committing such a change:

1. Read [docs/cache-proxy-safety.md](docs/cache-proxy-safety.md) and follow its
   checklist.
2. Run the live check on a scratch proxy, then on production after a
   maintenance restart:
   `.venv/bin/python scripts/cache_regression.py` → must print `RESULT: PASS`.
3. Tally 1-2 hours of real traffic with `scripts/cache_tally.py` and explain
   every break with `scripts/prefix_diff.py`.

Sensitive sites carry a `CACHE-PREFIX WARNING` comment
(`grep -rn "CACHE-PREFIX" src scripts deploy`). Unit tests are not evidence that
caching still works; only the live check above is.

The proxy is temporary: it goes once obs-cli shapes requests itself and no
conversation uses it ([docs/cache-proxy-safety.md](docs/cache-proxy-safety.md),
"The proxy is temporary").

**Never put the Claude Code billing placeholder** (`cch=` followed by five
zeros; refer to it only by the regex `cch=0{5}`) into your context, files,
prompts or commit messages. A session that has it in context stops caching;
start a fresh one.

**Never print secrets either.** Proxy logs and the daemon's environment also
hold Telegram bot tokens, the userbot session string, API keys and OAuth
tokens. Read source, logs, reports and process environments through the
ready-made filter, which hides both the placeholder and secrets:

```text
<command> | scripts/redact.sh
tr '\0' '\n' < /proc/<pid>/environ | scripts/redact.sh
```

It is best-effort; when you only need variable names, print names only
(`cut -d= -f1`). The stored request log and `scripts/cache_regression.py`
results do not contain credentials by design, but the runner's per-scenario
`.txt` files keep unfiltered harness stderr — filter them before quoting.

## Testing: end-to-end first

End-to-end tests are the test of record (Daniel, 2026-10-21: "e2e is the only
reliable way to test"). Prove a change with the E2E harness, and every release
with the live pre-deploy smoke (method `vm-obs-16`) and, while the cache proxy
exists, the live cache regression above. The harness (`deploy/obs-e2e`,
`tests/e2e`) is not merged into this branch yet; it runs from the E2E branches
against any worktree (`--code`). How to run it: vault note `Projects/Personal
Projects/OBS Platform/E2E Harness/How to Run.md`.
Add or extend an E2E test for what you change. Write no new unit tests, and
never run `pytest` on obs-test (production's container), in `/workspace/obs` or
in a worktree: the old unit suite is being deleted. Details: the vault note
`Projects/Personal Projects/OBS Platform/E2E Harness/Testing Protocol.md`
([docs/testing.md](docs/testing.md) is out of date until branch `obs-22-tp` merges).

## Every review checks the North Star

For any design or code change, the reviewer reads the OBS Successor North Star
(vault: `Projects/Personal Projects/OBS Platform/Architecture Review/OBS Successor
North Star.md`) and answers explicitly:

1. Does this keep the path open to an enterprise-grade, highly available,
   horizontally scalable runtime?
2. Does it keep one complete source of truth per agent (JSONL or a database),
   with exact fork and resume?
3. Does it avoid heavyweight processes per agent, keeping about 1,000
   simultaneously running agents in today's RAM within reach?
4. Does it keep the vault, the interfaces (Telegram included) and
   provider-specific workarounds out of the core?
5. Does it preserve existing features, or explicitly record a parity decision?
6. Does it avoid reintroducing patches such as repair proxies or binaries that
   can't be upgraded? (CLIProxyAPI as a plain subscription-to-API layer is
   allowed.)

A review that skips these questions is incomplete.

## Other

- Restarting production: `/workspace/obs/.venv/bin/python -m obs_agent.maintenance_restart`
  ([docs/maintenance-restart.md](docs/maintenance-restart.md)).
