"""Read-only post-hoc audit of a terminal module replay; no generation or fixes."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
import zipfile

import duckdb


ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def audit(output):
    report = read(output / 'report.json')
    manifest = read(output / 'experiment_manifest.json')
    guard = report['request_budget']
    if guard['cell'] is not None or report['unfinished_attempt_ids']:
        raise ValueError('Replay must be terminal with no unfinished requests.')
    starts = [json.loads(line) for file in (output / 'attempt-starts').glob('*.jsonl')
              for line in file.read_text(encoding='utf-8').splitlines()]
    ends = [json.loads(line) for file in (output / 'usage-ledger').glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines()]
    if not (len(starts) == len(ends) == guard['used'] <= 4
            and {row['attempt_id'] for row in starts} == {row['attempt_id'] for row in ends}
            and all(value <= 2 for value in guard['per_cell'].values())):
        raise ValueError('Budget/journal mismatch.')
    with zipfile.ZipFile(output / 'frozen_runtime.zip') as archive:
        for name, expected in manifest['runtime_hashes'].items():
            if hashlib.sha256(archive.read(name)).hexdigest() != expected:
                raise ValueError('Frozen archive mismatch: ' + name)
    snapshots = {name: read(output / (name + '_request.json')) for name in ('baseline', 'candidate')}
    for key in ('question', 'required_columns', 'output_contract_options'):
        if snapshots['baseline'][key] != snapshots['candidate'][key]:
            raise ValueError('Paired contract mismatch: ' + key)
    result = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'model_calls_in_audit': 0,
        'official_task_score': None, 'new_cohort_successes': None,
        'scope': 'Post-hoc module-only diagnostics; no feedback, output filtering or rescoring of official tasks.',
        'comparison': 'Exact same-name ID/value bags, not the official tolerance/permutation matcher.',
        'requests_started': len(starts), 'requests_completed': len(ends),
        'runtime_archive_files_verified': len(manifest['runtime_hashes']),
        'http_errors': sum(row.get('http_status') != 200 for row in ends),
        'unknown_usage_responses': sum(not row.get('usage_known') for row in ends),
        'provider_input_tokens': sum(int((row.get('usage') or {}).get('prompt_tokens') or 0) for row in ends),
        'provider_output_tokens': sum(int((row.get('usage') or {}).get('completion_tokens') or 0) for row in ends),
        'provider_cached_input_tokens': sum(int(((row.get('usage') or {}).get('prompt_tokens_details') or {}).get('cached_tokens') or 0) for row in ends),
        'observed_account_delta_usd': report.get('observed_account_delta_usd'),
        'last_observed_balance_usd': report.get('last_observed_balance_usd'),
        'actual_entry_packets_saved': True, 'raw_outbound_http_body_archived': False,
        'evidence_hashes': {name: digest(output / name) for name in (
            'report.json', 'experiment_manifest.json', 'baseline_request.json', 'candidate_request.json', 'frozen_runtime.zip')},
        'rows': []}
    reference = ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/gold/tickit002/tickit.duckdb'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        with duckdb.connect(str(reference), read_only=True, config={'threads': '1'}) as gold:
            reference_frame = gold.execute('SELECT * FROM fct_listings').fetchdf()
        with duckdb.connect(config={'threads': '1'}) as db:
            db.register('reference', reference_frame)
            for row in report['rows']:
                record = {key: row.get(key) for key in ('profile', 'generation_success', 'artifact_success',
                    'requests', 'seconds', 'rows', 'used_inputs')}
                artifact = output / row['profile'] / 'candidate.parquet'
                if not row['artifact_success']:
                    result['rows'].append(record)
                    continue
                db.from_parquet(str(artifact)).create_view('candidate', replace=True)
                columns = [item[0] for item in db.execute('SELECT * FROM candidate LIMIT 0').description]
                record.update(artifact_sha256=digest(artifact), reference_rows=len(reference_frame),
                    excess_rows=row['rows'] - len(reference_frame),
                    missing_reference_columns=[name for name in reference_frame.columns if name not in columns],
                    null_counts={name: db.execute('SELECT count(*) FROM candidate WHERE ' + identifier(name) + ' IS NULL').fetchone()[0]
                                 for name in columns})
                for side in ('candidate', 'reference'):
                    record[side + '_distinct_listing_ids'] = db.execute('SELECT count(DISTINCT list_id) FROM ' + side).fetchone()[0]
                record['extra_id_bag_rows'] = db.execute('SELECT count(*) FROM (SELECT list_id FROM candidate EXCEPT ALL SELECT list_id FROM reference)').fetchone()[0]
                record['missing_id_bag_rows'] = db.execute('SELECT count(*) FROM (SELECT list_id FROM reference EXCEPT ALL SELECT list_id FROM candidate)').fetchone()[0]
                if not record['missing_reference_columns']:
                    projection = ', '.join('CAST(' + identifier(name) + ' AS VARCHAR)' for name in reference_frame.columns)
                    record['extra_exact_string_bag_rows'] = db.execute('SELECT count(*) FROM (SELECT ' + projection + ' FROM candidate EXCEPT ALL SELECT ' + projection + ' FROM reference)').fetchone()[0]
                    record['missing_exact_string_bag_rows'] = db.execute('SELECT count(*) FROM (SELECT ' + projection + ' FROM reference EXCEPT ALL SELECT ' + projection + ' FROM candidate)').fetchone()[0]
                result['rows'].append(record)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT):
        raise ValueError('Output must be inside the workspace.')
    destination = output / 'offline_audit.json'
    if destination.exists():
        raise SystemExit('Audit already exists; never overwrite evidence.')
    result = audit(output)
    with destination.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
