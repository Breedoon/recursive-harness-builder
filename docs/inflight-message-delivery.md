# In-flight message delivery

## Cache-fidelity warning

**Do not deliver queued input in native hook `additionalContext`, and do not
relax cache-proxy stripping to make it visible.** The bundled CLI sends that
context live but omits it from JSONL. Forks and resumes cannot reconstruct it.
Preserving the live-only context changes the historical prefix and defeats
fork-cache sharing. This was reproduced using actual CLI live/fork/resume
requests, not inferred from synthetic examples. See
the README's critical maintainer warning for the normalization contract.

## Failure mechanism

Earlier queue delivery drained messages in tool hooks and emitted
`queue_delivered` before their returned `additionalContext` reached the model.
Cancellation or a vetoing hook could lose that input. Moving the drain to the
last PostToolUse check reduced that race but did not fix the persistence boundary:
the cache proxy correctly stripped the live-only notification after it had been
removed from the queue. A successful hook receipt did not prove message delivery.

## Delivery contract

- PreToolUse retains interrupt/native-tool/immutable-file guards and tool/session
  tracking. PostToolUse retains tracking and user hooks. Neither consumes queued
  input or emits `queue_delivered` for it.
- ConversationRunner submits queued input through the existing ordinary
  `client.query()` path. That input is part of normal JSONL conversation history,
  so parent, fork, and resume reconstruct the same normalized historical content.
- Delivery occurs **at the next tool boundary** (vault-b22t, 2026-12-10). On a
  Telegram route the PostToolUse / PostToolUseFailure hook returns
  `continue: false` whenever plain queued input waits. The CLI still finishes
  every tool of the wave, then ends its turn; the hook neither consumes the
  queue nor returns `additionalContext`. The runner sees `soft_queue_boundary`,
  skips terminal-completion recording and silent-response recovery, and submits
  the queued input through the ordinary `client.query()` path ("Address them,
  then continue your task"), so it is ordinary JSONL history. Soft
  continuations are not capped by `max_queue_continuations`. A Telegram reply
  to a message from before the running turn still waits for the turn end
  (the adapter may fork that message); a reply to the turn's own trigger or
  later messages is plain input. Antigravity (Gemini) routes run no OBS tool
  hooks and keep turn-end delivery.
- Blocking `AgentTaskOutput` returns early (`not_ready`, "new input is queued")
  when such input arrives for a Claude CLI caller, and the runner's
  background-fork wait also wakes on queued input.
- A queued batch becomes runner-owned before any query/preflight await and remains
  in `remaining_pending` on unaccepted query failure or cancellation. Adapters
  recover ownership before releasing the route, explicitly closing the runner if
  transport fails while it yields an event. Later arrivals follow it in order.
- After `query()` returns successfully, the batch is no longer pending and only
  then is `queue_delivered` emitted. A later response failure must not enqueue
  that already-submitted batch a second time. Repeated independent messages with
  identical text remain separate; there is no text-based deduplication.
- Pause/interrupt flags prevent automatic continuation, including a pause arriving
  during reconnect or a background-fork wait. A stop (`/stop`, AgentTaskStop)
  ends the turn but keeps queued input (vault-b22t; the old policy discarded it
  and reported "N queued messages discarded"). A person's kept message starts
  the next turn; teammate/system notices kept at the stop wait for the next turn
  instead of starting one (`TelegramSessionState.held_notice_ids`), while
  anything arriving after the stop wakes the agent as before. A latched task
  stop still delivers nothing until explicit new input. A `reset_session`
  schedule fire carries queued input into the fresh session as its first input
  (obs-16), with reply targets dropped. Kept input of an idle or stopped
  route survives a maintenance restart, a crash restart and a
  `/shutdown_autoresume` (vault-b22t.5; `docs/maintenance-restart.md`,
  startup step 8). Ordinary
  failure/shutdown cancellation retains unaccepted work.
  When the latest queued message targets a reply, the batch and its metadata stay
  pending for the adapter's existing latest-message routing policy.
- A lineage parent's message to its child is a re-check whose answer the
  parent waits for (ops-1100, obs-121). If the child is idle and can start at
  once, the team-worker wake routes that run's completion to the parent.
  Otherwise the message is delivered as any queued input is: injected into the
  child's running turn at its next tool boundary, or run as the child's next
  queued turn when its route or its lock is busy or its own topic still has a
  Telegram send pending (`_route_has_pending_ops`, counted per topic in
  `_route_pending_ops`). Before `00696e2` (vault-2069.25.3, 2026-12-20) this
  and the other wake and queue-delivery gates read `_chat_pending_ops`, which
  counts the whole chat, so one busy chat held every idle agent in it; that
  count now only drives the typing indicator, the transport worker's stop and
  the slow-send log. `_owe_parent_callback` then
  records the notice as owed to that parent (`_owed_route_callbacks`, per
  child route), unless the running turn already owes the parent its
  completion. When a turn on that route ends, `_run_and_send` calls
  `_fire_owed_route_callbacks`: each owed notice that turn took gets one
  task-notification to its parent with the turn's answer (status `failed`
  with the error if the turn failed). A notice still queued stays owed to
  the turn that takes it. The log shows `[team_wake] parent message queued
  for a busy child; the turn that takes it calls back` at the send and
  `[team_wake] called back parent after the turn that took its message` at
  the end. This also covers a running turn that owes nobody (a peer woke the
  child) or owes another agent. Before obs-121 such a turn owed nobody and the
  parent was never woken: from 2026-12-10 23:43Z to 2026-12-11 13:17Z, of 55
  re-checks the child answered, 25 woke the parent, 11 were queued with no
  wake and 19 could not be told apart from the log.
  Limits: the owed list lives only in memory, so a restart keeps the message
  (vault-b22t.5) but not the callback. A parent with a stop requested is not
  called back. Only the lineage parent is owed; a peer's or a grandparent's
  message is not. A running record whose child route has no state still takes
  the older pending-wake path (`wake_requested` + `wake_source_route`,
  replayed by `_replay_parent_owed_wakes_once`). A queued turn does not update
  the child's task record, so `AgentTaskOutput` still shows an older run
  (obs-121.4).
- The continuation limit and background wait policy remain bounded. Remaining
  queued input is returned to the adapter for the next eligible turn; Telegram's
  route-isolated background delivery handles idle queued work without serializing
  unrelated model turns.

`queue_delivered` acknowledges successful **SDK query handoff**, not model
compliance or a durable transaction receipt. The SDK does not expose a JSONL-fsync
acknowledgement: process crashes or failures after a write may remain ambiguous.
This patch does not claim crash-proof exactly-once delivery or solve every historic
route-binding error. It does not alter cache-proxy normalization behavior.

## Telegram normalization admission (vault-izcx)

Telegram update admission occurs after authorization but before the first ingress
await, not after file download, voice transcription or batch buffering. The
runtime set of pending message IDs rejects exact in-flight duplicates before they
can enter those operations twice. The existing persisted processed-input watermark supplies
the replay floor after restart. Already-admitted callbacks do not reapply that
floor when normalization completes: a newer text or short voice must not cancel
an earlier input merely by finishing first.

Delivery remains completion-ordered; this repair does not hold fast text behind
slow media, reorder existing conversation history or introduce an arrival-order
queue. The original update, sender and reply target remain attached. Processed
watermarks only advance, including the last member of a fragment batch or album,
while the first update remains the logical turn's representative. Clearing a
route clears the watermark and pending admission IDs. A canceled or failed single
attachment normalization releases its admission so it can be retried while still
above the processed cursor.

These cursors are not a durable inbound-message spool. An update interrupted
before normalization or SDK handoff is not made crash-proof by this change;
replaying below a restored processed cursor retains the existing stale-update
policy. Genuine transport-level out-of-order arrivals remain subject to that
policy; only asynchronous completion is allowed to overtake admission. New
messages with identical content but distinct increasing IDs remain independent.

`tests/test_telegram_inbound_admission.py` drives the actual ingress, attachment
normalizer, fragment/album buffers and route dispatch with synthetic download and
ASR boundaries. It includes a real turn-delivery adapter run with a model-free
runner, reverse voice completion, duplicate in-flight updates, queued delivery,
constituent replay suppression and persistent-cursor restoration. These local
proofs neither qualify provider caching nor demonstrate production deployment.

## Regression coverage

With development dependencies installed, relevant local library/mock and
loopback-only protocol suites are:

```sh
.venv/bin/pytest -q tests/test_hooks.py tests/test_inflight_message_delivery.py tests/test_runner.py tests/test_daemon.py tests/test_cache_proxy_reminder_span.py
```

These cover registered hooks retaining messages despite cancellation, hook vetoes,
parallel tool callbacks, pause and reply metadata; initial/continuation/background
query ownership on failure/cancellation; duplicate-content input; HTTP adapter
handoff; and the actual bundled CLI's parent JSONL plus native fork **and** resume
requests. The protocol tests use a loopback fake API and verify canonical queued
input survives normalization and persists once, while transient hook context is
stripped. They do not contact a provider or measure live provider cache hits.

Production deployment/restart and live Telegram validation require a separate
coordinated activation. Source edits and local tests alone are not a live fix.
