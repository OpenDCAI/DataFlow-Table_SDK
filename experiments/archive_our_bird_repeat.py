"""Publish a closed BIRD300 repeat, never treating unfinished tasks as evaluated."""

import argparse
from contextlib import redirect_stdout
import io
import math
from pathlib import Path

import archive_bird_partial as partial
import audit_claude_our_formal as auditor
import finish_claude_bird_repeats as rollover
import resume_bird_formal as recovery
import run_auto_model_repeats as live_check
import run_claude_our_formal as formal
from eval_model_windows import public_accounting


def percentile(values, fraction):
    values = sorted(values)
    index = (len(values) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (index - lower) * (values[upper] - values[lower])


def summarize(cohort, rows, prior_infra, model, parent, bird):
    if rollover.readiness(parent, bird, False) != 'ready':
        raise ValueError('A successful terminal 300-task sweep is required.')
    result = partial.build(cohort, rows, model)
    missing = set(cohort) - set(rows)
    if not missing.issubset(prior_infra):
        raise ValueError('Every unscored task requires a terminal infrastructure witness.')
    unscored, infra_p1, infra_p2, infra_reward = [], 0, 0, 0.0
    for task in cohort:
        if task not in missing:
            continue
        row = prior_infra[task]
        record = row['record']
        meta = record.get('metadata', {})
        if (row['task_id'] != task or record['task_id'] != task or row['arm'] != 'current'
                or record.get('error_class') not in ('infra_failure', 'cleanup_failure')
                or meta.get('model') != model):
            raise ValueError('Unscored witness is mismatched or not infrastructure evidence.')
        unscored.append({'task_id': task, 'accepted_attempt': row['attempt'],
                         'error_class': record['error_class']})
        # The live controller includes phase passes earned before an infra interruption.
        infra_p1 += bool(record.get('phase1_passed'))
        infra_p2 += bool(record.get('phase2_passed'))
        infra_reward += float(record.get('total_reward') or 0)
    current = bird['arms']['current']
    if (current['valid'] != len(rows) or current['infra'] != len(missing)
            or current.get('p1') != result['p1'] + infra_p1
            or current.get('p2') != result['p2'] + infra_p2
            or not math.isclose(float(current['reward']), result['reward_sum'] + infra_reward, abs_tol=1e-8)):
        raise ValueError('Terminal controller disagrees with canonical same-repeat evidence.')
    latencies = [row['elapsed_seconds'] for row in result['task_evidence']]
    result.update(status='closed_with_disclosed_unscored_tasks' if missing else 'closed_all_tasks_valid',
                  sweep_complete=True, fixed_denominator_p1_rate=result['p1'] / 300,
                  fixed_denominator_p2_rate=result['p2'] / 300,
                  fixed_denominator_avg_reward=result['reward_sum'] / 300,
                  unscored=unscored, unscored_count=len(missing), pending=0,
                  excluded_infra_partial_scores={'p1': infra_p1, 'p2': infra_p2, 'reward': infra_reward},
                  valid_only_p90_latency_seconds=percentile(latencies, .9) if latencies else None)
    result.pop('pending_task_ids')
    return result


def require_closed_accounting(accounting):
    if (accounting['duplicates'] or accounting['malformed']
            or accounting['unmatched_start_ids'] or accounting['unmatched_receipt_ids']
            or accounting['starts'] != accounting['receipts']):
        raise ValueError('Resolve unpaired, duplicate or malformed accounting before final publication.')


def archive(root, output):
    if output.exists():
        raise ValueError('Use a new artifact path; never overwrite published evidence.')
    parent, bird = formal.read(root / 'progress.json'), formal.read(root / 'bird/progress.json')
    if live_check.owner_live(root):
        raise ValueError('Evaluation processes must exit before final publication.')
    if rollover.readiness(parent, bird, False) != 'ready':
        raise ValueError('Partial, stopped or failed controllers cannot publish final results.')
    plan, config = formal.read(root / 'manifest.json'), formal.read(root / 'bird/runtime.json')
    frozen = root / 'bird_source'
    for name, expected in formal.read(frozen / 'freeze_hashes.json').items():
        if formal.digest(frozen / name) != expected:
            raise ValueError('Frozen BIRD source or input changed: ' + name)
    scoring = formal.read(frozen / 'plan.json')['scoring_data']
    if formal.digest(Path(config['scoring_data'])) != scoring['sha256']:
        raise ValueError('Official scoring data changed.')
    for segment in auditor.linked_roots(root):
        manifest = formal.read(segment / 'manifest.json')
        if (manifest['model'], manifest['replicate']) != (plan['model'], plan['replicate']):
            raise ValueError('Different models or repeats must never be unioned.')
    with redirect_stdout(io.StringIO()):
        auditor.audit(root)
    canonical = formal.read(root / 'canonical_readout.json')
    accounting = canonical['accounting']
    require_closed_accounting(accounting)
    cohort = config['task_ids']
    rows = recovery.retained_records(root, set(cohort))
    result = summarize(cohort, rows, recovery.prior_infra_attempts(root, set(cohort)),
                       plan['model'], parent, bird)
    if any(canonical['bird'][key] != result[target] for key, target in
           (('valid', 'valid_outcomes'), ('p1', 'p1'), ('p2', 'p2'))):
        raise ValueError('Canonical audit disagrees with the terminal report.')
    result.update(benchmark='bird-interact', mode='a-interact', agent='our', model=plan['model'],
                  replicate=plan['replicate'], archived_utc=formal.now(), model_calls_by_exporter=0,
                  all_valid_correct_and_wrong_retained=True, original_model_step_limit=20,
                  source_readout_sha256=formal.digest(root / 'canonical_readout.json'),
                  source_freeze_sha256=formal.digest(frozen / 'freeze_hashes.json'),
                  scoring_data_sha256=scoring['sha256'],
                  all_attempt_accounting=accounting,
                  model_cycle_accounting=public_accounting(plan, formal.read(root / 'shared_quota.json')['quota']),
                  explicit_product_profile=plan.get('explicit_product_profile'),
                  quota_checkpoint_utc=formal.read(root / 'shared_quota.json')['checked_utc'],
                  metric_scope='Full fixed 300-task denominator; unscored infrastructure tasks '
                               'contribute no passes or reward and remain explicitly unscored. '
                               'Latency and valid token totals cover valid outcomes only.',
                  accounting_scope='All-attempt counters cover the linked same-repeat segments. '
                                   'Observed shared debit includes other campaign work and is not '
                                   'a BIRD-only invoice. Missing/unknown usage is not free. '
                                   'This exporter makes no model or quota-network requests.')
    formal.write(output, result)
    print({key: result[key] for key in ('status', 'valid_outcomes', 'unscored_count',
                                      'p1', 'p2', 'fixed_denominator_avg_reward')})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    archive(args.root.resolve(), args.output.resolve())
