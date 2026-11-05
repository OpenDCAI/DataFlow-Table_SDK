"""Archive valid same-run BIRD metrics without rerunning tasks or exposing GT."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import statistics

import audit_claude_our_formal as auditor
import resume_bird_formal as recovery
import run_claude_our_formal as formal


FIELDS = ('task_id', 'database', 'elapsed_seconds', 'phase1_passed', 'phase2_passed',
          'total_reward', 'interaction_count', 'bird_coins_used', 'input_tokens',
          'output_tokens', 'cached_input_tokens', 'error_class')


def build(cohort, rows, model):
    if len(cohort) != 300 or len(set(cohort)) != 300 or not set(rows).issubset(cohort):
        raise ValueError('The fixed unique BIRD300 cohort is required.')
    evidence, latencies, errors, tokens = [], [], Counter(), Counter()
    for task in cohort:
        if task not in rows:
            continue
        row = rows[task]
        record = row['record']
        meta = record['metadata']
        if (row['task_id'] != task or record['task_id'] != task or row['arm'] != 'current'
                or record.get('error_class') in ('infra_failure', 'cleanup_failure')
                or meta['model'] != model or meta['model_step_limit'] != 20
                or not 0 <= meta['actual_model_calls'] <= 20):
            raise ValueError('Invalid, mismatched or over-budget record cannot be retained.')
        seconds = float(record['elapsed_seconds'])
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError('Finite nonnegative latency required.')
        latencies.append(seconds)
        errors[record.get('error_class') or 'none'] += 1
        for key in ('input_tokens', 'output_tokens', 'cached_input_tokens'):
            tokens[key] += int(record.get(key) or 0)
        encoded = json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()
        evidence.append({**{key: record.get(key) for key in FIELDS},
                         'accepted_attempt': row['attempt'], 'agent_model_calls': meta['actual_model_calls'],
                         'canonical_record_sha256': hashlib.sha256(encoded).hexdigest()})
    count = len(evidence)
    p1 = sum(bool(row['phase1_passed']) for row in evidence)
    p2 = sum(bool(row['phase2_passed']) for row in evidence)
    return {'status': 'PARTIAL_NOT_A_FULL_RUN', 'fixed_tasks': 300,
            'valid_outcomes': count, 'pending': 300 - count, 'p1': p1, 'p2': p2,
            'reward_sum': round(sum(float(row['total_reward'] or 0) for row in evidence), 10),
            'valid_prefix_p1_rate': p1 / count if count else None,
            'valid_prefix_p2_rate': p2 / count if count else None,
            'valid_only_mean_latency_seconds': statistics.mean(latencies) if latencies else None,
            'valid_only_p50_latency_seconds': statistics.median(latencies) if latencies else None,
            'valid_only_tokens': dict(tokens), 'valid_outcome_error_classes': dict(errors),
            'pending_task_ids': [task for task in cohort if task not in rows], 'task_evidence': evidence}


def archive(root, output):
    if output.exists():
        raise ValueError('Use a new checkpoint; preserve older published artifacts.')
    plan, config = formal.read(root / 'manifest.json'), formal.read(root / 'bird/runtime.json')
    frozen = root / 'bird_source'
    for name, expected in formal.read(frozen / 'freeze_hashes.json').items():
        if formal.digest(frozen / name) != expected:
            raise ValueError('Frozen BIRD source or input changed: ' + name)
    scoring = formal.read(frozen / 'plan.json')['scoring_data']
    if formal.digest(Path(config['scoring_data'])) != scoring['sha256']:
        raise ValueError('Official scoring data hash changed.')
    cohort = config['task_ids']
    rows = recovery.retained_records(root, set(cohort))
    result = build(cohort, rows, plan['model'])
    infra = recovery.prior_infra_attempts(root, set(cohort))
    journals = []
    for segment in auditor.linked_roots(root):
        manifest = formal.read(segment / 'manifest.json')
        if (manifest['model'], manifest['replicate']) != (plan['model'], plan['replicate']):
            raise ValueError('Cannot combine different models or repeats.')
        path = segment / 'bird/records.jsonl'
        if path.exists():
            journals.append({'path': str(path), 'sha256': formal.digest(path)})
    canonical = formal.read(root / 'canonical_readout.json')
    if canonical['bird']['valid'] != len(rows) or canonical['bird']['p1'] != result['p1'] or canonical['bird']['p2'] != result['p2']:
        raise ValueError('Checkpoint disagrees with canonical same-run accounting.')
    result.update(benchmark='bird-interact', mode='a-interact', model=plan['model'], agent='our',
                  replicate=plan['replicate'], archived_utc=formal.now(), model_calls_by_exporter=0,
                  all_valid_correct_and_wrong_retained=True, original_model_step_limit=20,
                  source_journals=journals, source_freeze_sha256=formal.digest(frozen / 'freeze_hashes.json'),
                  scoring_data_sha256=scoring['sha256'],
                  pending_prior_infra_attempt_numbers={task: row['attempt'] for task, row in infra.items() if task not in rows},
                  pending_local_budget_cancellations=[task for task, row in infra.items()
                      if task not in rows and 'Run stopped before upstream dispatch' in str(row['record'].get('error', ''))],
                  segment_accounting=formal.read(root / 'bird/progress.json').get('accounting'),
                  shared_checkpoint_accounting=canonical['accounting'],
                  accounting_scope='Shared campaign debit can include other benchmarks/repeats; ledger counters '
                                   'cover the linked same-repeat segments only. Not a BIRD-only invoice. '
                                   'Unknown/unreceipted calls are not zero cost. Local budget cancellations are not upstream HTTP errors.',
                  metric_scope='Rates and latency cover the valid prefix only, not a completed 300-task run. '
                               'No datasets, GT, SQL answers, requests, credentials or error payloads are exported.')
    formal.write(output, result)
    print({key: result[key] for key in ('status', 'valid_outcomes', 'pending', 'p1', 'p2', 'reward_sum')})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    archive(args.root.resolve(), args.output.resolve())
