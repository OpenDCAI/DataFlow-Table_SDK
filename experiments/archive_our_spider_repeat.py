"""Export a closed same-replicate Spider readout without datasets or SQL answers."""

import argparse
from collections import Counter
from contextlib import redirect_stdout
import io
import statistics
from copy import deepcopy
from pathlib import Path

import audit_claude_our_formal as auditor
import run_auto_model_repeats as live_check
import run_claude_our_formal as formal
import run_latest_our_claude_repeats as repeats
from run_our_model_formal import accepted_product
from eval_quota import spent_usd
from eval_model_windows import public_accounting


def percentile(values, fraction):
    values = sorted(values)
    index = (len(values) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (index - lower) * (values[upper] - values[lower])


def reviewed_sibling_stop(segment, continuation):
    """A reviewed BIRD hold may interrupt Spider, but cannot waive final coverage."""
    if continuation is None:
        return None
    plan = formal.read(continuation / 'manifest.json')
    reference = plan.get('operator_protocol_review') or {}
    path = Path(reference.get('path', '')).resolve()
    if (plan.get('continuation_from') != str(segment.resolve())
            or not path.is_relative_to(segment.parent.resolve()) or not path.is_file()
            or formal.digest(path) != reference.get('sha256')):
        return None
    marker_path = segment / 'dispatch-stop.json'
    if not marker_path.exists():
        return None
    marker, review = formal.read(marker_path), formal.read(path)
    from datetime import datetime
    if (marker.get('reason') != 'repeated_structured_output_failures'
            or marker.get('benchmark') != 'bird'
            or review.get('kind') != 'offline_protocol_stop_review_not_a_score_change'
            or review.get('model_calls_by_review') != 0
            or review.get('source_product_unchanged') is not True
            or review.get('protocol_options_changed') is not False
            or review.get('old_failed_tasks_retried') is not False
            or datetime.fromisoformat(review['reviewed_utc']) > datetime.fromisoformat(plan['created_utc'])):
        return None
    return {'review_sha256': reference['sha256'], 'marker_sha256': formal.digest(marker_path),
            'marker_path': str(marker_path.resolve())}


def reviewed_preflight_timeout(segment, job, continuation):
    """Accept a recovered zero-call setup timeout, never an uncompleted task."""
    if continuation is None or job.get('state') != 'preflight_error' or job.get('quality_valid'):
        return None
    if job.get('phase') != 'preflight' or job.get('exit_code') != 1:
        return None
    directory = segment / 'spider' / job['id']
    log = directory / 'preflight.stdout.log'
    if not log.is_file() or any(path.stat().st_size for path in directory.rglob('*.jsonl')):
        return None
    text = log.read_text(encoding='utf-8', errors='replace')
    if ('subprocess.TimeoutExpired:' not in text or "'parse'" not in text
            or 'timed out after 120 seconds' not in text):
        return None
    old = formal.read(segment / 'manifest.json')
    plan = formal.read(continuation / 'manifest.json')
    if (plan.get('continuation_from') != str(segment.resolve())
            or (plan.get('model'), plan.get('replicate'), plan.get('opening_quota'))
            != (old.get('model'), old.get('replicate'), old.get('opening_quota'))
            or plan.get('shared_model_steps_per_task') != 20):
        return None
    ref = plan.get('operator_infrastructure_recovery_review') or {}
    path = Path(ref.get('path', '')).resolve()
    if (not path.is_relative_to(segment.parent.resolve()) or not path.is_file()
            or formal.digest(path) != ref.get('sha256')):
        return None
    review = formal.read(path)
    if (review.get('kind') != 'finite_same_repeat_infrastructure_recovery'
            or review.get('model_calls_by_review') != 0
            or review.get('unchanged_source_and20_model_step_limit') is not True
            or review.get('original_financial_origin_preserved') is not True
            or review.get('valid_wrong_answers_retried') is not False
            or review.get('zero_call_preflight_timeout_task') != job['task_id']
            or review.get('zero_call_preflight_log_sha256') != formal.digest(log)):
        return None
    scheduled = formal.read(continuation / 'spider_jobs.json')
    later = formal.read(continuation / 'spider/progress.json')
    resumed = [row for row in later.get('jobs', []) if row.get('task_id') == job['task_id']]
    if (job['task_id'] not in {row['task_id'] for row in scheduled} or len(resumed) != 1
            or resumed[0].get('state') not in ('completed', 'preflight_blocked', 'resource_blocked',
                                               'infra_watchdog', 'worker_error')):
        return None
    return {'job_id': job['id'], 'task_id': job['task_id'],
            'log_sha256': formal.digest(log), 'review_sha256': ref['sha256']}


def evidenced_snapshot(segment, continuation=None):
    """Attach verified exception evidence without rewriting original job states."""
    state = deepcopy(formal.read(segment / 'spider/progress.json'))
    state.pop('verified_sibling_stop_review', None)
    state.pop('verified_zero_call_preflight_recoveries', None)
    proof = reviewed_sibling_stop(segment, continuation)
    if proof:
        state['verified_sibling_stop_review'] = proof
    for job in state.get('jobs', []):
        job.pop('verified_reference_input_missing', None)
        if job['state'] == 'preflight_error' and auditor.missing_reference_preflight(segment, job):
            job['verified_reference_input_missing'] = True
        proof = reviewed_preflight_timeout(segment, job, continuation)
        if proof:
            state.setdefault('verified_zero_call_preflight_recoveries', []).append(proof)
    return state


def terminal_circuit(state):
    missing = {job['id'] for job in state.get('jobs', []) if job.get('verified_reference_input_missing')}
    recovered = {proof['job_id'] for proof in state.get('verified_zero_call_preflight_recoveries', [])}
    review = state.get('verified_sibling_stop_review') or {}
    return all(row.get('reason') == 'worker_error' or
               (row.get('reason') == 'shared_parent_dispatch_stop'
                and review.get('review_sha256') and review.get('marker_sha256')
                and row.get('marker') == review.get('marker_path')) or
               (row.get('reason') == 'preflight_error' and row.get('detail') == 'preflight_process_failed'
                and row.get('job') in missing | recovered) for row in state.get('circuit_breaker', []))


def require_terminal_sweep(state, expected_ids):
    jobs = state.get('jobs', [])
    ids = [job['task_id'] for job in jobs]
    if (state.get('state') not in ('completed', 'circuit_stopped')
            or state.get('workers_active') or len(ids) != len(set(ids))
            or set(ids) != set(expected_ids)
            or any(job['state'] not in ('completed', 'preflight_blocked', 'resource_blocked',
                                       'infra_watchdog', 'worker_error')
                   and not (job['state'] == 'preflight_error' and job.get('verified_reference_input_missing'))
                   for job in jobs)
            or not terminal_circuit(state)):
        raise ValueError('Every scheduled task must be terminal before publication.')


def merge_terminal_sweeps(cohort, snapshots):
    latest = {}
    for state, expected in snapshots:
        jobs = state.get('jobs', [])
        ids = [job['task_id'] for job in jobs]
        if (state.get('state') not in ('completed', 'circuit_stopped') or state.get('workers_active')
                or len(ids) != len(set(ids)) or set(ids) != set(expected)
                or any(job['state'] == 'running' for job in jobs)
                or not terminal_circuit(state)):
            raise ValueError('Each prior segment must be closed and match its scheduled cohort.')
        latest.update({job['task_id']: job for job in jobs})
    # A crashed segment can leave queued rows, but every such row must become
    # terminal later in this same repeat. Never waive the final full-cohort gate.
    require_terminal_sweep({'state': 'completed', 'jobs': list(latest.values())}, cohort)
    return latest


def summarize(cohort, canonical, latest, witnesses):
    if len(set(cohort)) != len(cohort) or len(cohort) != 67:
        raise ValueError('The fixed unique Spider67 cohort is required.')
    ids = [job['task_id'] for job in canonical]
    if len(set(ids)) != len(ids) or not set(ids).issubset(cohort):
        raise ValueError('Duplicate or out-of-cohort valid outcome.')
    latencies, tokens, mechanisms, evidence = [], Counter(), Counter(), []
    for job in canonical:
        summary, digest, guard = witnesses[job['task_id']]
        record = summary['record']
        if (record['task_id'] != job['task_id'] or not job.get('quality_valid')
                or record.get('error_class') in ('infra_failure', 'cleanup_failure')
                or summary.get('errors') or summary.get('unknown_usage')
                or summary['score']['correct'] != job['score']
                or summary['score']['submitted'] != job['submitted']):
            raise ValueError('Canonical outcome does not match its valid trial evidence.')
        budget = summary['request_budget']
        zero_call_reuse = (job.get('delivery_mechanism') == 'provided_input_only'
                           and summary.get('requests') == 0 and summary.get('module_calls') == 0
                           and budget == {'used': 0, 'limit': 0}
                           and not any(record.get(key) for key in
                                       ('input_tokens', 'output_tokens', 'cached_input_tokens')))
        if not zero_call_reuse and (budget['limit'] != 20 or not 0 <= budget['used'] <= 20):
            raise ValueError('Trial did not respect the frozen 20-request limit.')
        if (guard.get('memory_limit_bytes') != 8589934592
                or not guard.get('assigned_before_execution')
                or guard.get('status') != 'exited'):
            raise ValueError('Expected uniform R3 8GiB preassigned memory protection.')
        latencies.append(float(record['elapsed_seconds']))
        for key in ('input_tokens', 'output_tokens', 'cached_input_tokens'):
            tokens[key] += int(record.get(key) or 0)
        if job['score']:
            mechanisms[job.get('delivery_mechanism', 'unknown')] += job['score']
        evidence.append({'task_id': job['task_id'], 'score': job['score'],
                         'submitted': job['submitted'], 'summary_sha256': digest,
                         'model_requests': budget['used'], 'zero_model_input_reuse': zero_call_reuse})
    unscored = {}
    for task in cohort:
        if task in ids:
            continue
        job = latest[task]
        state = job['state']
        category = ('reference_input_missing' if job.get('verified_reference_input_missing') else
                    'reference_preflight' if state == 'preflight_blocked' else
                    'memory_limit' if state == 'resource_blocked' else
                    'worker_runtime_failure' if state == 'worker_error' else
                    'scorer' if job.get('scorer_error') else
                    'wall_clock_watchdog' if state == 'infra_watchdog' else
                    'transport' if job.get('error_class') == 'infra_failure' else 'other_unscored')
        unscored.setdefault(category, []).append(task)
    return {'fixed_tasks': len(cohort), 'valid_outcomes': len(canonical),
            'submitted': sum(job['submitted'] for job in canonical),
            'correct': sum(job['score'] for job in canonical),
            'fixed_denominator_accuracy': sum(job['score'] for job in canonical) / len(cohort),
            'correct_mechanisms': dict(mechanisms), 'valid_record_tokens': dict(tokens),
            'latency_valid_only': ({'mean': statistics.mean(latencies),
                                    'p50': percentile(latencies, .5),
                                    'p90': percentile(latencies, .9)} if latencies else None),
            'unscored': unscored, 'task_evidence': evidence}


def archive(root, output, *, closing_quota_path=None):
    if output.exists():
        raise ValueError('Use a new artifact path; do not overwrite a published result.')
    if formal.read(root / 'progress.json')['state'] != 'controllers_closed':
        raise ValueError('Final controller must be closed before publication.')
    if live_check.owner_live(root):
        raise ValueError('Final evaluation processes are still alive.')
    with redirect_stdout(io.StringIO()):
        auditor.audit(root)
    readout = formal.read(root / 'canonical_readout.json')
    if readout['accounting']['duplicates'] or readout['accounting']['malformed']:
        raise ValueError('Resolve duplicate or malformed evidence before publication.')
    plan = formal.read(root / 'manifest.json')
    expected = formal.read(Path(plan['campaign']) / 'campaign.json')['product_fingerprint']
    if expected != accepted_product(root):
        raise ValueError('Campaign product does not match the accepted R1 snapshot.')
    reference = formal.read(formal.ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts'
                            / 'latest_our_claude_r1_20261101/summary.json')
    snapshots = []
    segments = auditor.linked_roots(root)
    for index, segment in enumerate(segments):
        manifest = formal.read(segment / 'manifest.json')
        if (manifest['model'], manifest['replicate']) != (plan['model'], plan['replicate']):
            raise ValueError('Different models or replicates must never be unioned.')
        if manifest['shared_model_steps_per_task'] != 20:
            raise ValueError('The configured model-request limit changed.')
        if repeats.source_fingerprint(segment / 'stable_profile_r1/source') != expected:
            raise ValueError('Frozen product source changed.')
        state = evidenced_snapshot(segment, segments[index + 1] if index + 1 < len(segments) else None)
        scheduled = formal.read(segment / 'spider_jobs.json')
        snapshots.append((state, [job['task_id'] for job in scheduled]))
    latest = merge_terminal_sweeps(plan['benchmarks']['spider']['task_ids'], snapshots)
    witnesses = {}
    for job in readout['spider']['jobs']:
        folder = Path(job['result_root']) / job['id']
        file = folder / 'trial/summary.json'
        witnesses[job['task_id']] = (formal.read(file), formal.digest(file),
                                     formal.read(folder / 'trial-resource-limit.json'))
    result = summarize(plan['benchmarks']['spider']['task_ids'],
                       readout['spider']['jobs'], latest, witnesses)
    quota_cutoff = None
    if closing_quota_path:
        from datetime import datetime
        snapshot = formal.read(closing_quota_path)
        closing_quota = snapshot['opening_quota']
        quota_cutoff = snapshot['created_utc']
        if (datetime.fromisoformat(quota_cutoff) < datetime.fromisoformat(formal.read(root / 'progress.json')['updated_utc'])
                or any(type(closing_quota.get(key)) is not int for key in ('total_used', 'total_available', 'total_granted'))
                or closing_quota['total_used'] < plan['opening_quota']['total_used']):
            raise ValueError('Declared closing quota predates closure or the cumulative origin.')
    else:
        formal.common.credentials()
        closing_quota = formal.query_quota()
        quota_cutoff = formal.now()
    initial_plan = formal.read(segments[0] / 'manifest.json')
    opening_quota = initial_plan['actual_preparation_quota']
    result.update(status='closed_with_disclosed_unscored_tasks', benchmark='spider2-dbt',
                  model=plan['model'], agent='our', replicate=plan['replicate'],
                  product_commit=(plan.get('explicit_product_profile') or {}).get('source_commit') or reference['measured_product_commit'],
                  actual_agent_request_limit=20, trial_tree_memory_limit_mib=8192,
                  source_readout_sha256=formal.digest(root / 'canonical_readout.json'),
                  all_attempt_accounting=readout['accounting'],
                  model_cycle_accounting=public_accounting(plan, closing_quota),
                  explicit_product_profile=plan.get('explicit_product_profile'),
                  reviewed_sibling_stops=[{key: value for key, value in state['verified_sibling_stop_review'].items()
                                          if key != 'marker_path'}
                      for state, _ in snapshots if state.get('verified_sibling_stop_review')],
                  reviewed_zero_call_preflight_recoveries=[proof for state, _ in snapshots
                      for proof in state.get('verified_zero_call_preflight_recoveries', [])],
                  observed_repeat_account_debit_usd=spent_usd(opening_quota, closing_quota),
                  observed_campaign_account_debit_usd=spent_usd(plan['opening_quota'], closing_quota),
                  available_usd=closing_quota['total_available'] / 500000,
                  archived_utc=formal.now(), model_calls_by_exporter=0,
                  closing_quota_source=str(closing_quota_path) if closing_quota_path else 'read_only_live_account_query',
                  quota_cutoff_utc=quota_cutoff,
                  accounting_scope='Attempt counters cover linked same-repeat segments only, including their original sibling work. '
                                   'Separate BIRD continuation branches are not added to these counters. '
                                   'Account debit covers the shared campaign up to the declared cutoff, not isolated Spider spending.',
                  cost_scope='Account movement includes failed attempts; not a provider invoice. '
                             'Valid-only token/latency totals exclude unscored attempts. '
                             'Unknown receipts are not zero cost. Earlier CLI baselines are historical.')
    formal.write(output, result)
    print({key: result[key] for key in ('valid_outcomes', 'submitted', 'correct', 'unscored',
                                      'observed_repeat_account_debit_usd')})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--closing-quota-campaign', type=Path,
                        help='Use the next nonoverlapping campaign opening as an explicit account cutoff, not its later spending.')
    args = parser.parse_args()
    archive(args.root.resolve(), args.output.resolve(),
            closing_quota_path=args.closing_quota_campaign.resolve() if args.closing_quota_campaign else None)
