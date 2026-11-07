"""Continue the same Our-only BIRD300 cohort; keep every valid old outcome."""

import argparse
import csv
from contextlib import redirect_stdout
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys

import audit_claude_our_formal as auditor
import resume_spider_formal as supervisor
import run_claude_our_formal as formal
from eval_model_windows import attach_evidence, observed_plan_spend


def retained_records(previous, cohort):
    records = {}
    for root in auditor.linked_roots(previous):
        file = root / 'bird/records.jsonl'
        if not file.exists():
            continue
        for row in auditor.events(file, []):
            if row['arm'] != 'current' or row['task_id'] not in cohort:
                raise ValueError('Unexpected BIRD arm or task in the same-run journal.')
            if row['record'].get('error_class') in ('infra_failure', 'cleanup_failure'):
                continue
            if row['task_id'] in records:
                raise ValueError('Duplicate valid BIRD task; cannot choose by score.')
            records[row['task_id']] = row
    return records


def process_alive(pid):
    if sys.platform != 'win32':
        raise ValueError('Live sibling recovery requires the Windows process check.')
    result = subprocess.run(['tasklist.exe', '/FI', 'PID eq ' + str(int(pid)),
                             '/FO', 'CSV', '/NH'], capture_output=True, check=True)
    return any(len(row) > 1 and row[1] == str(int(pid))
               for row in csv.reader(result.stdout.decode(errors='replace').splitlines()))


def require_bird_closed(previous, allow_live_spider=False):
    state = formal.read(previous / 'progress.json')
    if state['state'] == 'controllers_closed':
        return
    branch = state.get('children', {}).get('bird', {})
    if (not allow_live_spider or branch.get('running') is not False
            or branch.get('exit_code') is None or not branch.get('pid')):
        raise ValueError('Previous BIRD controller must be confirmed closed.')
    if process_alive(branch['pid']):
        raise ValueError('Previous BIRD process is still alive.')
    progress = formal.read(previous / 'bird/progress.json')
    if progress['state'] not in ('stopped', 'completed', 'coordinator_interrupted'):
        raise ValueError('BIRD journal is not terminal.')
    if (previous / 'bird/coordinator.lock').exists():
        raise ValueError('BIRD admission lock is still held.')
    if any(w.get('pid') and process_alive(w['pid']) for w in progress.get('workers', [])):
        raise ValueError('Previous BIRD task process is still alive.')


def prior_infra_attempts(previous, cohort):
    latest = {}
    for segment in auditor.linked_roots(previous):
        path = segment / 'bird/records.jsonl'
        if path.exists():
            for row in auditor.events(path, []):
                if row['task_id'] not in cohort or row['arm'] != 'current':
                    raise ValueError('Prior attempt outside the fixed cohort.')
                if row['record'].get('error_class') in ('infra_failure', 'cleanup_failure'):
                    key = row['task_id']
                    if row['attempt'] >= latest.get(key, {}).get('attempt', 0):
                        latest[key] = row
    return latest


def amended_limit(old, previous, amendment):
    if amendment is None:
        return old['observed_stop_usd']
    limit = amendment.get('new_observed_stop_usd')
    prior = amendment.get('previous_observed_stop_usd')
    if (amendment.get('user_confirmed') is not True
            or amendment.get('authorization_source') != 'explicit_user_reply'
            or not amendment.get('question_id')
            or amendment.get('model') != old['model']
            or amendment.get('opening_quota') != old['opening_quota']
            or amendment.get('reserve_usd') != old['reserve_usd']
            or type(limit) not in (int, float) or not math.isfinite(limit)
            or type(prior) not in (int, float) or not math.isfinite(prior)
            or not (prior <= limit and (old['observed_stop_usd'] <= prior or old['observed_stop_usd'] == limit))
            or not previous.resolve().is_relative_to(Path(amendment['campaign_root']).resolve())):
        raise ValueError('Invalid or out-of-scope budget amendment; never reset cumulative spending.')
    return limit


def prepare(root, previous, bird_origin, *, allow_live_spider=False, first_service_port=8800,
            budget_amendment=None, accounting_evidence=None, runtime_amendment=None):
    if root.exists():
        raise ValueError('Fresh continuation directory required.')
    require_bird_closed(previous, allow_live_spider)
    new_lock = supervisor.verify_lock(previous, runtime_amendment)
    with redirect_stdout(io.StringIO()):
        auditor.audit(previous)
    old = attach_evidence(formal.read(previous / 'manifest.json'), accounting_evidence)
    amendment = formal.read(budget_amendment) if budget_amendment else None
    limit = amended_limit(old, previous, amendment)
    if old['model'] != 'claude-sonnet-5':
        confirmation = formal.read(previous / 'route-confirmation.json')
        if confirmation.get('model') != old['model']:
            raise ValueError('BIRD continuation model route was not explicitly confirmed.')
    config = formal.read(bird_origin / 'bird/runtime.json')
    cohort = config['task_ids']
    if len(cohort) != 300 or len(set(cohort)) != 300 or config['arms'] != ['current']:
        raise ValueError('The original fixed300/Our cohort changed.')
    frozen = bird_origin / 'bird_source'
    for name, expected in formal.read(frozen / 'freeze_hashes.json').items():
        if formal.digest(frozen / name) != expected:
            raise ValueError('Frozen BIRD source/data preparation changed: ' + name)
    scoring = formal.read(frozen / 'plan.json')['scoring_data']
    if formal.digest(Path(config['scoring_data'])) != scoring['sha256']:
        raise ValueError('Official scoring data changed.')
    formal.common.credentials()
    quota = formal.query_quota()
    spent = observed_plan_spend({**old, 'observed_stop_usd': limit}, quota)
    if spent >= limit or quota['total_available'] <= old['reserve_usd'] * 500000:
        raise ValueError('Original shared budget or reserve prevents new dispatch.')
    retained = retained_records(previous, set(cohort))
    prior_infra = prior_infra_attempts(previous, set(cohort))
    prior_infra = {task: row for task, row in prior_infra.items() if task not in retained}
    if allow_live_spider:
        with (previous / 'bird/recovery-claim.json').open('x', encoding='utf-8') as claim:
            json.dump({'continuation': str(root), 'created_utc': formal.now()}, claim)
    root.mkdir(parents=True)
    if (previous / 'route-confirmation.json').exists():
        shutil.copy2(previous / 'route-confirmation.json', root / 'route-confirmation.json')
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc')
    shutil.copytree(frozen, root / 'bird_source', ignore=ignore)
    shutil.copytree(previous / 'stable_profile_r1/source', root / 'stable_profile_r1/source', ignore=ignore)
    formal.write(root / 'runtime_lock.json', new_lock)
    runtime = root / 'bird/runtime'
    shutil.copytree(bird_origin / 'bird/runtime', runtime, ignore=ignore)
    # Transport accounting and retained-record scheduling only; no product,
    # scorer, model prompt, action policy or budget changes.
    for name in ('run_comparison.py', 'runtime_common.py'):
        shutil.copy2(formal.ROOT / 'experiments/bird_interact' / name, runtime / name)
    changed = [name for name in ('run_comparison.py', 'runtime_common.py')
               if formal.digest(runtime / name) != formal.digest(bird_origin / 'bird/runtime' / name)]
    ports = [first_service_port + 100 * i for i in range(4)]
    config.update(source_root=str(root / 'bird_source'), service_ports=ports,
        observed_stop_usd=limit, reserve_usd=old['reserve_usd'],
        simulator_service_ports=[port + 1 for port in ports], workers=4,
        opening_quota={**old['opening_quota'], 'time_utc': formal.now(), 'available_units': old['opening_quota']['total_available'],
                       'available_usd': old['opening_quota']['total_available'] / 500000},
        common_transport_revision='sse_error_usage_tail_retained_outcomes_20261101',
        # Begin this continuation with one live task despite prior successes.
        continuation_startup_gate=True)
    if old.get('model_budget_evidence'):
        config.update(model=old['model'], model_budget_evidence=old['model_budget_evidence'])
    formal.write(root / 'bird/runtime.json', config)
    formal.write(root / 'bird/runtime_hashes.json', {
        p.relative_to(root / 'bird').as_posix(): formal.digest(p) for p in runtime.rglob('*') if p.is_file()})
    (root / 'bird/retained-records.jsonl').write_text(
        ''.join(json.dumps(retained[task], ensure_ascii=True) + '\n' for task in cohort if task in retained), encoding='utf-8')
    # Seed attempt numbers, not answers: otherwise every recovery resets the retry cap.
    (root / 'bird/records.jsonl').write_text(
        ''.join(json.dumps(prior_infra[task], ensure_ascii=True) + '\n'
                for task in cohort if task in prior_infra), encoding='utf-8')
    readout = formal.read(previous / 'canonical_readout.json')
    formal.write(root / 'retained_spider_valid.json', readout['spider']['jobs'])
    plan = {**old, 'created_utc': formal.now(), 'continuation_from': str(previous),
        'observed_stop_usd': limit,
        'bird_origin': str(bird_origin), 'actual_preparation_quota': quota,
        'active_benchmarks': ['bird'], 'workers': {'bird': 4, 'spider': 0},
        'bird_prior_valid_retained': len(retained), 'bird_pending': len(cohort) - len(retained),
        'coordinator': str(Path(supervisor.__file__).resolve()),
        'coordinator_sha256': formal.digest(Path(supervisor.__file__)),
        'source_snapshot': str(root / 'stable_profile_r1/source'),
        'transport_only_runtime_changes': changed, 'retained_valid_results_retried': False,
        'continuation_startup_gate': True}
    plan.update(same_replicate_continuation=True, independent_replicate=False,
                sibling_spider_may_be_running=allow_live_spider,
                prior_infra_attempt_numbers_preserved=True)
    plan['runtime_lock_sha256'] = formal.digest(root / 'runtime_lock.json')
    if runtime_amendment:
        plan['operational_amendment'] = {'path': str(Path(runtime_amendment).resolve()),
                                         'sha256': formal.digest(runtime_amendment)}
    if budget_amendment:
        plan.update(budget_amendment_file=str(budget_amendment.resolve()),
                    budget_amendment_sha256=formal.digest(budget_amendment),
                    original_budget_opening_preserved=True)
    formal.write(root / 'manifest.json', plan)
    formal.write(root / 'continuation_provenance.json', {
        'origin': str(previous), 'bird_origin': str(bird_origin),
        'old_bird_progress_sha256': formal.digest(bird_origin / 'bird/progress.json'),
        'retained_tasks': list(retained), 'all_valid_correct_and_wrong_retained': True,
        'product_snapshot_unchanged': True, 'runtime_changes': changed,
        'scoring_data_sha256': scoring['sha256'], 'historical_answers_merged': False})
    formal.write(root / 'prior_infra_attempts.json', {
        task: row['attempt'] for task, row in prior_infra.items()})
    formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(), 'quota': quota})
    formal.write(root / 'bird/progress.json', {'state': 'prepared', 'completed': len(retained), 'total': 300})
    formal.write(root / 'progress.json', {'state': 'prepared', 'updated_utc': formal.now()})
    print(json.dumps({'retained': len(retained), 'pending': len(cohort) - len(retained),
        'available_usd': quota['total_available'] / 500000, 'shared_observed_debit_usd': spent}))


def preflight(root):
    """Exercise the official scorer without sending any request to a model."""
    formal.common.credentials()
    sys.path.insert(0, str(root / 'bird/runtime'))
    import run_comparison as bird
    config = formal.read(root / 'bird/runtime.json')
    bird.start_service(root / 'bird', 1, config['service_ports'][0])
    subprocess.run([sys.executable, str(root / 'bird/runtime/preflight_official.py'),
                    '--output', str(root / 'bird')], cwd=formal.ROOT, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--previous', type=Path)
    parser.add_argument('--bird-origin', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--allow-live-spider', action='store_true')
    parser.add_argument('--first-service-port', type=int, default=8800)
    parser.add_argument('--budget-amendment', type=Path)
    args = parser.parse_args()
    if args.prepare_only:
        prepare(args.output.resolve(), args.previous.resolve(), args.bird_origin.resolve(),
                allow_live_spider=args.allow_live_spider, first_service_port=args.first_service_port,
                budget_amendment=args.budget_amendment)
    else:
        root = args.output.resolve()
        preflight(root)
        supervisor.run(root)
