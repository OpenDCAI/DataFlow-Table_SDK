"""Continue the same Our-only BIRD300 cohort; keep every valid old outcome."""

import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys

import audit_claude_our_formal as auditor
import resume_spider_formal as supervisor
import run_claude_our_formal as formal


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


def prepare(root, previous, bird_origin):
    if root.exists():
        raise ValueError('Fresh continuation directory required.')
    if formal.read(previous / 'progress.json')['state'] != 'controllers_closed':
        raise ValueError('Previous shared coordinator must be closed.')
    supervisor.verify_lock(previous)
    with redirect_stdout(io.StringIO()):
        auditor.audit(previous)
    old = formal.read(previous / 'manifest.json')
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
    spent = (old['opening_quota']['total_available'] - quota['total_available']) / 500000
    if spent >= old['observed_stop_usd'] or quota['total_available'] <= old['reserve_usd'] * 500000:
        raise ValueError('Original shared budget or reserve prevents new dispatch.')
    retained = retained_records(previous, set(cohort))
    root.mkdir(parents=True)
    ignore = shutil.ignore_patterns('__pycache__', '*.pyc')
    shutil.copytree(frozen, root / 'bird_source', ignore=ignore)
    shutil.copytree(previous / 'stable_profile_r1/source', root / 'stable_profile_r1/source', ignore=ignore)
    shutil.copy2(previous / 'runtime_lock.json', root / 'runtime_lock.json')
    runtime = root / 'bird/runtime'
    shutil.copytree(bird_origin / 'bird/runtime', runtime, ignore=ignore)
    # Transport accounting and retained-record scheduling only; no product,
    # scorer, model prompt, action policy or budget changes.
    for name in ('run_comparison.py', 'runtime_common.py'):
        shutil.copy2(formal.ROOT / 'experiments/bird_interact' / name, runtime / name)
    changed = [name for name in ('run_comparison.py', 'runtime_common.py')
               if formal.digest(runtime / name) != formal.digest(bird_origin / 'bird/runtime' / name)]
    config.update(source_root=str(root / 'bird_source'), service_ports=[8800, 8900, 9000, 9100],
        simulator_service_ports=[8801, 8901, 9001, 9101], workers=4,
        opening_quota={'time_utc': formal.now(), 'available_units': old['opening_quota']['total_available'],
                       'available_usd': old['opening_quota']['total_available'] / 500000},
        common_transport_revision='sse_error_usage_tail_retained_outcomes_20261101',
        # Begin this continuation with one live task despite prior successes.
        continuation_startup_gate=True)
    formal.write(root / 'bird/runtime.json', config)
    formal.write(root / 'bird/runtime_hashes.json', {
        p.relative_to(root / 'bird').as_posix(): formal.digest(p) for p in runtime.rglob('*') if p.is_file()})
    (root / 'bird/retained-records.jsonl').write_text(
        ''.join(json.dumps(retained[task], ensure_ascii=True) + '\n' for task in cohort if task in retained), encoding='utf-8')
    readout = formal.read(previous / 'canonical_readout.json')
    formal.write(root / 'retained_spider_valid.json', readout['spider']['jobs'])
    plan = {**old, 'created_utc': formal.now(), 'continuation_from': str(previous),
        'bird_origin': str(bird_origin), 'actual_preparation_quota': quota,
        'active_benchmarks': ['bird'], 'workers': {'bird': 4, 'spider': 0},
        'bird_prior_valid_retained': len(retained), 'bird_pending': len(cohort) - len(retained),
        'coordinator': str(Path(supervisor.__file__).resolve()),
        'coordinator_sha256': formal.digest(Path(supervisor.__file__)),
        'source_snapshot': str(root / 'stable_profile_r1/source'),
        'transport_only_runtime_changes': changed, 'retained_valid_results_retried': False,
        'continuation_startup_gate': True}
    formal.write(root / 'manifest.json', plan)
    formal.write(root / 'continuation_provenance.json', {
        'origin': str(previous), 'bird_origin': str(bird_origin),
        'old_bird_progress_sha256': formal.digest(bird_origin / 'bird/progress.json'),
        'retained_tasks': list(retained), 'all_valid_correct_and_wrong_retained': True,
        'product_snapshot_unchanged': True, 'runtime_changes': changed,
        'scoring_data_sha256': scoring['sha256'], 'historical_answers_merged': False})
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
    args = parser.parse_args()
    if args.prepare_only:
        prepare(args.output.resolve(), args.previous.resolve(), args.bird_origin.resolve())
    else:
        root = args.output.resolve()
        preflight(root)
        supervisor.run(root)
