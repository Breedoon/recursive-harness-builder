#!/usr/bin/env python3
"""Compare rollout cohorts in the same UTC hours, without displaying conversation text.

Example: python scripts/core_compare.py --model gpt-example --since 2026-12-01T00:00:00Z --until 2026-12-02T00:00:00Z --ledger /path/core-metrics.jsonl

Input is the opt-in ledger written by obs_agent.core_metrics. Turn starts must
be recorded for both cohorts. Optional --tasks supplies one JSON object per task:
{task_id, runtime, model, started_at, ended_at, outcome, coverage_complete,
turn_ids}; times are Unix seconds, outcome success/failure/unknown, and complete
must mean all model turns of the task, including children, are in turn_ids.
The comparison refuses task cost when any listed turn is missing or unmeasured.
Provider model IDs, session changes, missing usage and incomplete observations are never guessed. This observational comparison
is not proof of causation: workload mix, correlated sessions and dropped ledger
records can still bias it. Each UTC hour receives equal weight. Its bootstrap
interval resamples hours, not turns. A direction is reported only with 8 matched
hours, 30 measured turns and 10 sessions per arm, and an interval entirely
beyond a practically meaningful threshold. Otherwise the result is inconclusive.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
import statistics
from collections import defaultdict
from pathlib import Path


def time_value(text):
    value = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('timestamps need a timezone')
    return value.timestamp()


def load(path):
    starts, ends = {}, {}
    with path.open(encoding='utf-8') as f:
        for number, line in enumerate(f, 1):
            try:
                row = json.loads(line)
            except ValueError:
                raise ValueError(f'ledger line {number} is invalid; coverage cannot be trusted') from None
            kind, key = row.get('kind'), row.get('turn_id')
            if kind not in ('begin', 'end') or not isinstance(key, str):
                raise ValueError(f'ledger line {number} has no valid kind or turn id')
            target = starts if kind == 'begin' else ends
            if key in target:
                raise ValueError(f'duplicate {kind} at ledger line {number}; coverage cannot be trusted')
            target[key] = row
    return starts, ends


def metrics(begin, end, cache_read_weight, write_weight):
    out = {'unfinished': 1.0 if end is None else 0.0}
    if end is None:
        return out
    status = end.get('status')
    if status in ('completed', 'error', 'stopped'):
        out['error'] = float(status == 'error')
    if isinstance(end.get('visible_wait_seconds'), (int, float)) and end['visible_wait_seconds'] >= 0:
        out['visible_wait_seconds'] = end['visible_wait_seconds']
    requests = end.get('requests')
    if not end.get('usage_unknown') and isinstance(requests, list) and requests:
        weights = []
        hits = []
        read = total = 0
        for r in requests:
            vals = [r.get(k) for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')]
            if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in vals):
                return out
            weights.append(vals[0] + cache_read_weight * vals[1] + write_weight * vals[2] + 5 * vals[3])
            read += vals[1]
            total += sum(vals[:3])
            if type(r.get('adjusted_cache_hit')) is bool:
                hits.append(int(r['adjusted_cache_hit']))
        out['weighted_tokens'] = sum(weights)
        if total:
            out['cache_read_share'] = read / total
        if hits:
            out['adjusted_cache_hit_share'] = statistics.mean(hits)
    return out


def bootstrap(by_hour, metric, threshold, seed):
    blocks = []
    ns = {'today': 0, 'core': 0}
    eligible = {'today': 0, 'core': 0}
    sessions = {'today': set(), 'core': set()}
    for hour, groups in sorted(by_hour.items()):
        usable = {side: [r for r in groups[side] if metric in r['metrics']] for side in ('today', 'core')}
        if not usable['today'] or not usable['core']:
            continue
        for side in usable:
            eligible[side] += len(groups[side])
            ns[side] += len(usable[side])
            sessions[side].update(r['session'] for r in usable[side] if r['session'])
        a, b = (statistics.mean(r['metrics'][metric] for r in usable[s]) for s in ('today', 'core'))
        blocks.append((a, b))
    if not blocks:
        return {'matched_hours': 0, 'verdict': 'inconclusive: no matched observations'}
    a = statistics.mean(x for x, _ in blocks)
    b = statistics.mean(y for _, y in blocks)
    diff = b - a
    rng = random.Random(seed)
    deltas = []
    for _ in range(3000):
        sample = [blocks[rng.randrange(len(blocks))] for _ in blocks]
        deltas.append(statistics.mean(y - x for x, y in sample))
    deltas.sort()
    lo, hi = deltas[74], deltas[2924]
    margin = threshold if metric in ('unfinished', 'error', 'adjusted_cache_hit_share', 'cache_read_share', 'task_success') else abs(a) * threshold
    sufficient = (len(blocks) >= 8 and min(ns.values()) >= 30 and min(map(len, sessions.values())) >= 10
                  and all(ns[s] / eligible[s] >= .8 for s in ns))
    verdict = 'inconclusive'
    if sufficient and lo > margin:
        verdict = 'higher than practical threshold (observational)'
    elif sufficient and hi < -margin:
        verdict = 'lower than practical threshold (observational)'
    elif sufficient and -margin <= lo <= hi <= margin:
        verdict = 'within practical threshold (observational)'
    return {'matched_hours': len(blocks), 'turns': ns, 'eligible_turns': eligible,
            'sessions': {k: len(v) for k, v in sessions.items()},
            'today_mean': a, 'core_mean': b, 'core_minus_today': diff,
            'hour_bootstrap_95pct': [lo, hi], 'practical_threshold': margin, 'verdict': verdict}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--ledger', type=Path, required=True)
    p.add_argument('--model', required=True, help='exact provider model id')
    p.add_argument('--since', required=True, help='inclusive timezone-aware ISO timestamp')
    p.add_argument('--until', required=True, help='exclusive timezone-aware ISO timestamp; also observation cutoff')
    p.add_argument('--cache-read-weight', type=float, help='required; e.g. 0.1 Luna, 0.05 Terra')
    p.add_argument('--cache-write-weight', type=float, default=1.25, help='unknown write TTL assumed 1.25; disclose uncertainty')
    p.add_argument('--tasks', type=Path, help='optional JSONL task outcomes and complete turn-id lists')
    args = p.parse_args()
    if args.cache_read_weight is None or not 0 <= args.cache_read_weight <= 1:
        p.error('--cache-read-weight is required and must be between 0 and 1')
    if not math.isfinite(args.cache_write_weight) or args.cache_write_weight < 0:
        p.error('invalid --cache-write-weight')
    since, until = time_value(args.since), time_value(args.until)
    if since >= until or until > dt.datetime.now(dt.timezone.utc).timestamp():
        p.error('require since < until <= now')
    starts, ends = load(args.ledger)
    hours = defaultdict(lambda: {'today': [], 'core': []})
    quality = defaultdict(int)
    observed = {}
    for key, start in starts.items():
        t, side = start.get('started_at'), start.get('runtime')
        if not isinstance(t, (int, float)) or not since <= t < until or side not in ('today', 'core'):
            continue
        end = ends.get(key)
        if end and (not isinstance(end.get('ended_at'), (int, float)) or end['ended_at'] < t):
            quality['invalid_end'] += 1
            continue
        if end and end['ended_at'] >= until:
            end = None
        model = (end or {}).get('model') or start.get('intended_model')
        if not model:
            quality['unknown_model'] += 1
            continue
        if model != args.model:
            continue
        if end is None and until - t < 3600:
            quality['recent_censored'] += 1
            continue
        if end and end.get('usage_unknown') == 'missing cache detail':
            quality['missing_cache_detail_' + side] += 1
        measures = metrics(start, end, args.cache_read_weight, args.cache_write_weight)
        session = (end or {}).get('session_id') or start.get('session_id')
        if not session:
            # A first turn can die before the CLI assigns an id. It still
            # counts toward unfinished turns, not toward distinct sessions.
            quality['unknown_session'] += 1
        record = {'metrics': measures, 'session': session, 'runtime': side, 'model': model, 'ended': end is not None}
        hours[int(t // 3600)][side].append(record)
        observed[key] = record
    quality['orphan_ends'] = len(set(ends) - set(starts))
    total = {side: sum(len(groups[side]) for groups in hours.values()) for side in ('today', 'core')}
    quality['observed_turns'] = total
    task_hours = defaultdict(lambda: {'today': [], 'core': []})
    if args.tasks:
        seen_tasks = set()
        for number, line in enumerate(args.tasks.read_text(encoding='utf-8').splitlines(), 1):
            task = json.loads(line)
            tid = task.get('task_id')
            if not isinstance(tid, str) or tid in seen_tasks:
                raise ValueError(f'invalid or duplicate task id at line {number}')
            seen_tasks.add(tid)
            side, started, ended = task.get('runtime'), task.get('started_at'), task.get('ended_at')
            if (task.get('model') != args.model or side not in ('today', 'core')
                    or not isinstance(started, (int, float)) or not isinstance(ended, (int, float))
                    or not since <= started < ended < until):
                continue
            ids = task.get('turn_ids')
            if (task.get('coverage_complete') is not True or not isinstance(ids, list) or not ids
                    or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
                quality['task_incomplete'] += 1
                continue
            turns = [observed.get(i) for i in ids]
            if any(not r or r['runtime'] != side or r['model'] != args.model or not r['ended']
                   or 'weighted_tokens' not in r['metrics'] for r in turns):
                quality['task_missing_turns_or_usage'] += 1
                continue
            outcome = task.get('outcome')
            measures = {'task_weighted_tokens': sum(r['metrics']['weighted_tokens'] for r in turns)}
            if outcome in ('success', 'failure'):
                measures['task_success'] = float(outcome == 'success')
            task_hours[int(started // 3600)][side].append({'metrics': measures, 'session': tid})
    report = {'model': args.model, 'since': args.since, 'until': args.until,
              'notes': ['Comparisons are observational, not causal; hours are bootstrap blocks and session dependence across hours is not captured.',
                        'Cache read share is cached input / all input per turn. Adjusted hit share counts HITs among classifiable requests per turn (95% of adjusted prefix or >=50% and <2000 tokens apart).',
                        'Unmatched starts older than one hour are unfinished as of the cutoff, not necessarily failed; recent starts are censored.',
                        'Visible waits exclude unreported waits and queue delay. Transcript usage can differ from provider billing; unknown cache write TTL uses the specified assumption.',
                        'Task outcomes and cost per task require an independently complete task-to-turn and outcome ledger; completeness is asserted by that ledger, not verified here.',
                        'Coverage excludes events that failed before a begin was persisted; a dropped end looks unfinished.'],
              'quality': dict(quality), 'metrics': {}}
    for metric, threshold in [('weighted_tokens', .05), ('cache_read_share', .02),
                              ('adjusted_cache_hit_share', .02), ('error', .02),
                              ('unfinished', .02), ('visible_wait_seconds', .05)]:
        result = bootstrap(hours, metric, threshold, 137)
        result['coverage_all_hours'] = {side: sum(metric in r['metrics'] for groups in hours.values() for r in groups[side]) for side in ('today', 'core')}
        report['metrics'][metric] = result
    for metric, threshold in [('task_weighted_tokens', .05), ('task_success', .02)]:
        report['metrics'][metric] = bootstrap(task_hours, metric, threshold, 137)
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
