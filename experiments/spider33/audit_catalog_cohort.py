"""Offline terminal audit of a fixed catalog cohort, without historical union."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import statistics
import zipfile


ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def events(directory, kind):
    return [json.loads(line) for file in (directory / kind).glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]


def canonical(hashes):
    return {name.replace('\\', '/'): digest for name, digest in hashes.items()}


def verify_body(directory, row):
    snapshot = row['request_snapshot']
    path = (directory / snapshot['path']).resolve()
    if not path.is_relative_to(directory.resolve()):
        raise ValueError('Request snapshot escaped its trial.')
    if hashlib.sha256(path.read_bytes()).hexdigest() != snapshot['sha256']:
        raise ValueError('Missing/changed request body snapshot.')
    body = read(path)
    if body.get('model') != row['requested_model'] or body.get('max_tokens') != row.get('max_tokens'):
        raise ValueError('Request snapshot differs from the durable start event.')
    if not snapshot['redacted']:
        chars = sum(len(str(message.get('content') or '')) for message in body.get('messages') or [])
        if chars != row['message_chars']:
            raise ValueError('Request message sizes do not match the snapshot.')


def audit(cohort):
    manifest = read(cohort / 'experiment_manifest.json')
    progress = read(cohort / 'cohort/progress.json')
    if progress['workers_active'] or progress['state'] in {'running', 'waiting_for_quota_check'}:
        raise ValueError('Wait for a terminal queue before performing the final audit.')
    prior = read(ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json')
    old = {row['task_id']: row for row in prior['rows'] if row['profile'] == 'enhanced'}
    if len(manifest['task_ids']) != 62 or set(manifest['task_ids']) != set(old):
        raise ValueError('Cohort must be the same62 predeclared tasks.')
    if (manifest['module_policy'] != 'input_catalog' or manifest['shared_model_requests'] != 20
            or manifest['grace'] != 0 or manifest['paid_task_retries'] != 0
            or manifest['historical_answers_merged'] or manifest['workers'] != 4):
        raise ValueError('Unexpected experiment policy.')
    with zipfile.ZipFile(cohort / 'frozen_runtime.zip') as archive:
        for name, digest in manifest['runtime_hashes'].items():
            if hashlib.sha256(archive.read(name)).hexdigest() != digest:
                raise ValueError('Frozen runtime archive was changed.')
    drift = [name for name, digest in manifest['runtime_hashes'].items()
             if not (ROOT / name).is_file() or hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest]
    summaries = list((cohort / 'cohort').glob('*/trial/summary.json'))
    if len({read(path)['task_id'] for path in summaries}) != len(summaries):
        raise ValueError('Duplicate paid results cannot be aggregated.')
    if {read(path)['task_id'] for path in summaries} - set(manifest['task_ids']):
        raise ValueError('Undeclared paid task found.')
    all_starts, all_ends, rows = {}, {}, []
    for task_id in manifest['task_ids']:
        base = cohort / 'cohort' / (task_id + '__enhanced')
        directory = base / 'trial'
        starts, ends = events(directory, 'attempt-starts'), events(directory, 'usage-ledger')
        for target, values in ((all_starts, starts), (all_ends, ends)):
            for row in values:
                identity = row['attempt_id']
                if identity in target:
                    raise ValueError('Duplicate request identity.')
                target[identity] = row
        if len(starts) > 20:
            raise ValueError('Per-task20-request authorization exceeded.')
        for row in starts:
            verify_body(directory, row)
        summary = read(directory / 'summary.json') if (directory / 'summary.json').exists() else None
        state = next(job['state'] for job in progress['jobs'] if job['task_id'] == task_id)
        result = {'task_id': task_id, 'original_queue_state': state, 'requests': len(starts),
                  'valid': False, 'submitted': 0, 'correct': 0,
                  'prior_correct': old[task_id]['success'], 'score_errors': [], 'error_class': None}
        if summary:
            config = read(directory / 'trial_config.json')
            if summary['request_budget'] != {'used': len(starts), 'limit': 20}:
                raise ValueError('Trial summary/request ledger budget mismatch.')
            provenance = canonical(summary['record']['metadata']['module_source_hashes']) == manifest['source_hashes']
            if canonical(config['sources']) != manifest['source_hashes'] or not provenance:
                raise ValueError('Trial did not use the declared frozen product.')
            if (config['shared_model_request_limit'] != 20 or config['model'] != manifest['model']
                    or config['module_generation_policy']['enhanced_input_mode'] != 'logical_catalog'
                    or config['module_generation_policy']['enhanced_candidate_mode'] != 'off'
                    or config['module_generation_policy']['enhanced_context_mode'] != 'input_aware'
                    or summary['record']['metadata'].get('completion_grace_used')):
                raise ValueError('Trial policy drift.')
            errors = [row['error'] for row in summary['score']['rows'] if row.get('error')]
            valid = summary['record'].get('error_class') != 'infra_failure' and not errors
            result.update(valid=valid, submitted=summary['score']['submitted'],
                          correct=summary['score']['correct'] if valid else 0,
                          score_errors=errors, error_class=summary['record'].get('error_class'),
                          elapsed_seconds=summary['record']['elapsed_seconds'], usage=summary['usage'])
        proof = base / 'preflight_bounded_smoke/preflight.json'
        if proof.exists():
            gate = read(proof)
            validator = proof.parent / 'validator.py'
            if (gate['model_calls'] != 0 or not gate['ready_for_model']
                    or gate['validator_sha256'] != hashlib.sha256(validator.read_bytes()).hexdigest()
                    or canonical(gate['sources']) != manifest['source_hashes']):
                raise ValueError('Independent zero-model gate proof is inconsistent.')
            result['independent_gate_proof'] = str(proof.relative_to(cohort))
        rows.append(result)
    if len(all_starts) > 1240 or set(all_ends) - set(all_starts):
        raise ValueError('Total authorization exceeded or unmatched completion event.')
    valid = [row for row in rows if row['valid']]
    correct = sum(row['correct'] for row in valid)
    unfinished = sorted(set(all_starts) - set(all_ends))
    complete = len(valid) == 62 and not unfinished and not drift
    usage = {'input': 0, 'output': 0, 'cached_input': 0}
    for row in all_ends.values():
        tokens = row.get('usage') or {}
        usage['input'] += int(tokens.get('prompt_tokens') or tokens.get('input_tokens') or 0)
        usage['output'] += int(tokens.get('completion_tokens') or tokens.get('output_tokens') or 0)
        usage['cached_input'] += int((tokens.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
    account_file = cohort / 'pilot_accounting.json'
    supplemental_account = cohort / 'unpaid_gate_completion/pilot_accounting.json'
    account = read(account_file) if account_file.exists() else {}
    supplemental = read(supplemental_account) if supplemental_account.exists() else {}
    initial, final = account.get('initial'), supplemental.get('final') or account.get('final')
    report = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'audit_model_calls': 0,
              'complete': complete, 'fixed_denominator': 62, 'valid_outcomes': len(valid),
              'pending_or_unscored': 62 - len(valid), 'official_correct': correct,
              'fixed_cohort_accuracy_or_lower_bound': correct / 62,
              'target_verified': complete and correct >= 21, 'historical_answers_merged': False,
              'submitted': sum(row['submitted'] for row in rows),
              'mean_latency_seconds': statistics.mean(row['elapsed_seconds'] for row in valid) if valid else None,
              'requests_started': len(all_starts), 'requests_completed': len(all_ends),
              'request_body_snapshots_verified': len(all_starts), 'unfinished_attempt_ids': unfinished,
              'http_errors': sum(row.get('http_status') != 200 for row in all_ends.values()),
              'unknown_usage_responses': sum(not row.get('usage_known') for row in all_ends.values()),
              'usage': usage, 'runtime_archive_files_verified': len(manifest['runtime_hashes']),
              'runtime_drift': drift, 'original_queue_circuit': progress['circuit_breaker'],
              'prior_same_valid_tasks_correct': sum(row['prior_correct'] for row in valid),
              'new_only_correct': [row['task_id'] for row in valid if row['correct'] and not row['prior_correct']],
              'prior_only_correct': [row['task_id'] for row in valid if row['prior_correct'] and not row['correct']],
              'rows': rows, 'observed_account_delta_usd': None, 'latest_balance_usd': None,
              'cost_scope': 'Non-additive account delta, not a per-token invoice; unknown attempts are retained.'}
    if initial and final:
        report.update(observed_account_delta_usd=(initial['total_available'] - final['total_available']) / 500000,
                      latest_balance_usd=final['total_available'] / 500000)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort, output = args.cohort.resolve(), args.output.resolve()
    if not cohort.is_relative_to(ROOT) or not output.is_relative_to(cohort) or output.exists():
        raise SystemExit('Use a fresh additive audit inside the cohort.')
    report = audit(cohort)
    with output.open('x', encoding='utf-8') as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps({key: report[key] for key in ('complete', 'valid_outcomes', 'official_correct',
        'pending_or_unscored', 'target_verified', 'requests_started', 'requests_completed',
        'unknown_usage_responses', 'observed_account_delta_usd')}))


if __name__ == '__main__':
    main()
