"""Execute the frozen provided-database route, separately from model accuracy.

Copies the original official starting database byte-for-byte. No SQL generation,
DBT mutation, per-label candidate choice, retries or model calls are performed.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.score import score_submission_isolated
from prepare_aggregate_repair_diagnostic import offline
from run_portfolio_selection import read, write, digest


def prepare(selection_dir, output):
    selection_dir, output = selection_dir.resolve(), output.resolve()
    if (output.exists() or not output.is_relative_to(ROOT / 'runs')
            or not selection_dir.is_relative_to(ROOT / 'runs')):
        raise ValueError('Owned eligibility and fresh result paths required.')
    selection_file = selection_dir / 'eligibility_manifest.json'
    frozen = read(selection_file)
    if (frozen.get('denominator') != 62 or frozen.get('labels_read_for_eligibility') is not False
            or digest(selection_dir / 'audit.py') != frozen['audit_sha256']):
        raise ValueError('The public-only frozen selector changed.')
    tasks = [task for task in frozen['tasks'] if task['eligible']]
    if not tasks or len(tasks) > 12:
        raise ValueError('This is a bounded provided-input experiment, not cohort expansion.')
    output.mkdir(parents=True)
    submission = output / 'submission'
    submission.mkdir()
    receipts, candidates = [], []
    for task in tasks:
        identity = task['task_id']
        if not identity.replace('_', '').isalnum():
            raise ValueError('Unsafe task identity.')
        source = (ROOT / task['source']['path']).resolve()
        allowed = (ROOT / 'external/spider2-upstream/spider2-dbt/examples' / identity).resolve()
        if not source.is_relative_to(allowed) or source.is_symlink():
            raise ValueError('Unowned or redirected starting database.')
        expected = task['source']['sha256']
        if digest(source) != expected:
            raise ValueError('Starting database changed since policy freeze.')
        for name, fingerprint in task['public_file_hashes'].items():
            if digest(ROOT / name) != fingerprint:
                raise ValueError('Public coverage contract changed.')
        target = submission / identity / source.name
        target.parent.mkdir()
        shutil.copy2(source, target)
        if digest(target) != expected:
            raise ValueError('Provided-database copy is not byte-identical.')
        candidates.append({'instance_id': identity, 'answer_or_path': target.name, 'answer_type': 'file'})
        receipts.append({'task_id': identity, 'source': str(source), 'source_sha256': expected,
            'candidate_path': str(target.relative_to(output)), 'candidate_sha256': expected,
            'missing_models_covered': [row['name'] for row in task['missing_models']],
            'model_calls': 0, 'mechanism': 'provided_input_database_reuse_not_sql_reasoning'})
    (submission / 'results_metadata.jsonl').write_text('\n'.join(json.dumps(row) for row in candidates) + '\n', encoding='utf-8')
    manifest = {'prepared_utc': datetime.now(timezone.utc).isoformat(),
        'eligibility_manifest_sha256': digest(selection_file), 'source_labels_read_for_selection': False,
        'runtime_sha256': digest(Path(__file__)), 'model_calls': 0, 'api_cost_usd': 0,
        'automatic_retries': False, 'dbt_runs': 0, 'formal_results_modified': False,
        'candidate_metadata_sha256': digest(submission / 'results_metadata.jsonl'),
        'receipts': receipts,
        'scope': 'Execution of a frozen provided-input route only. Not a new full cohort, '
                 'not new SQL reasoning, and no automatic promotion on passing scores.'}
    write(output / 'manifest.json', manifest)
    return manifest


def finish(output, manifest, timeout):
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    metadata = output / 'submission/results_metadata.jsonl'
    if digest(metadata) != manifest['candidate_metadata_sha256']:
        raise ValueError('Submission metadata changed after candidate freeze.')
    raw = score_submission_isolated(spider2_dbt_root=root, submission_dir=output / 'submission',
                                    candidate_timeout_seconds=timeout)
    write(output / 'official_raw_report.json', raw)
    identities = [row['instance_id'] for row in raw['rows']]
    expected = {receipt['task_id'] for receipt in manifest['receipts']}
    if len(identities) != len(expected) or set(identities) != expected:
        raise ValueError('Scorer task identities differ from the frozen candidate set.')
    if digest(metadata) != manifest['candidate_metadata_sha256']:
        raise ValueError('Submission metadata changed during scoring.')
    rows = []
    for row in raw['rows']:
        receipt = next(item for item in manifest['receipts'] if item['task_id'] == row['instance_id'])
        source_same = digest(Path(receipt['source'])) == receipt['source_sha256']
        candidate_same = digest(output / receipt['candidate_path']) == receipt['candidate_sha256']
        if not source_same or not candidate_same:
            error, score = 'source_or_candidate_changed_during_score', None
        else:
            error, score = row.get('error'), row['score'] if not row.get('error') else None
        rows.append({'task_id': row['instance_id'], 'score': score, 'error': error,
            'source_unchanged': source_same, 'candidate_unchanged': candidate_same,
            'mechanism': receipt['mechanism']})
        write(output / (row['instance_id'] + '.json'), rows[-1])
    if digest(Path(__file__)) != manifest['runtime_sha256']:
        raise ValueError('Runtime changed during experiment; no mixed-policy publication.')
    report = {'model_calls': 0, 'api_cost_usd': 0, 'dbt_runs': 0, 'rows': rows,
        'correct': sum(row['score'] == 1 for row in rows),
        'incorrect': sum(row['score'] == 0 for row in rows),
        'unknown': sum(row['score'] is None for row in rows), 'selected_tasks': len(rows),
        'fixed_cohort_denominator': 62, 'fresh_full_cohort_accuracy_verified': False,
        'scorer_timeout_seconds': timeout, 'formal_results_modified': False,
        'scope': manifest['scope']}
    write(output / 'report.json', report)
    return {key: value for key, value in report.items() if key not in {'rows', 'scope'}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--eligibility-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--scorer-timeout-seconds', type=float, default=180)
    args = parser.parse_args()
    if not 1 <= args.scorer_timeout_seconds <= 180:
        raise SystemExit('Local scorer protection must be between one and 180 seconds.')
    with offline():
        manifest = prepare(args.eligibility_dir, args.output)
        print(json.dumps({'selected_tasks': len(manifest['receipts']), 'model_calls': 0}), flush=True)
        print(json.dumps(finish(args.output.resolve(), manifest, args.scorer_timeout_seconds)), flush=True)
