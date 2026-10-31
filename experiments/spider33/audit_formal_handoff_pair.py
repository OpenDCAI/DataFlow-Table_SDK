"""Read-only closure of the one-task authorized pair; no answer repair or model calls."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import duckdb

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261022/formal_handoff_pair_r1'


def main():
    destination = OUTPUT / 'formal_pair_integrity.json'
    if destination.exists():
        raise SystemExit('Closure receipt already exists; never overwrite.')
    manifest = json.loads((OUTPUT / 'experiment_manifest.json').read_text(encoding='utf-8'))
    terminal = json.loads((OUTPUT / 'terminal_audit.json').read_text(encoding='utf-8'))
    progress = json.loads((OUTPUT / 'pilot/progress.json').read_text(encoding='utf-8'))
    assert manifest['pilot_tasks'] == ['tickit002']
    assert manifest['authorized_request_limit'] == manifest['maximum_planned_model_requests'] == 40
    assert progress['state'] == 'completed' and progress['workers_active'] == 0
    assert len(progress['jobs']) == 2 and all(row['state'] == 'completed' for row in progress['jobs'])
    assert terminal['requests_within_budget'] and terminal['runtime_hashes_verified_in_archive'] == 69
    starts, ends, rows = [], [], []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline closure forbids network')):
        for profile in ('control', 'enhanced'):
            trial = OUTPUT / 'pilot' / ('tickit002__' + profile) / 'trial'
            summary = json.loads((trial / 'summary.json').read_text(encoding='utf-8'))
            assert summary['request_budget']['used'] <= 20
            for directory, target in [('attempt-starts', starts), ('usage-ledger', ends)]:
                for file in (trial / directory).glob('*.jsonl'):
                    target.extend(json.loads(line) for line in file.read_text(encoding='utf-8').splitlines())
            packet_rows = []
            for call in summary['record']['metadata']['extraction_module_calls']:
                record = call['module_request']
                packet_path = (trial / 'module-artifacts' / record['snapshot_path']).resolve()
                assert packet_path.is_relative_to((trial / 'module-artifacts').resolve())
                raw = packet_path.read_bytes()
                assert hashlib.sha256(raw).hexdigest() == record['sha256']
                packet = json.loads(raw)
                context = json.loads(packet['semantic_context'])
                assert 'untrusted_sql_proposal' in context
                assert packet['required_columns'] == (record['required_columns'] or None)
                packet_rows.append({'model_path': packet['model_path'],
                    'required_columns': packet['required_columns'], 'input_aliases': packet['input_aliases'],
                    'input_scope': packet['input_scope'], 'snapshot_sha256_verified': True})
            row = {'profile': profile, 'submitted': summary['score']['submitted'],
                'official_correct': summary['score']['correct'], 'score_errors': summary['score']['rows'],
                'agent_error': summary['record'].get('error_class'),
                'requests': summary['request_budget']['used'], 'seconds': summary['record']['elapsed_seconds'],
                'input_tokens': summary['usage']['input'], 'output_tokens': summary['usage']['output'],
                'request_packets': packet_rows}
            # Public source definition: sellers are users with at least one sale.
            # These post-hoc counts do not alter the candidate or become model feedback.
            candidate = trial / 'submission/tickit002/tickit.duckdb'
            with duckdb.connect(str(candidate), read_only=True, config={'threads': '1'}) as db:
                tables = {item[0] for item in db.execute('SHOW TABLES').fetchall()}
                required = {'fct_listings', 'stg_tickit__listings', 'int_sellers_extracted_from_users'}
                if required.issubset(tables):
                    counts = db.execute('SELECT count(*), count(DISTINCT list_id) FROM stg_tickit__listings').fetchone()
                    assert counts[0] == counts[1], 'No membership attribution through ambiguous listing IDs.'
                    outside = db.execute('SELECT count(*) FROM fct_listings f JOIN stg_tickit__listings l '
                        'ON f.list_id=l.list_id WHERE NOT EXISTS (SELECT 1 FROM int_sellers_extracted_from_users s '
                        'WHERE s.user_id=l.seller_id)').fetchone()[0]
                    count = db.execute('SELECT count(*) FROM fct_listings').fetchone()[0]
                    row['public_seller_membership_diagnostic'] = {'candidate_rows': count,
                        'outside_public_seller_population': outside,
                        'inside_public_seller_population': count - outside,
                        'not_a_repaired_candidate_or_new_score': True}
                else:
                    row['public_seller_membership_diagnostic'] = {'unavailable': sorted(required - tables)}
            rows.append(row)
    start_ids = {row['attempt_id'] for row in starts}
    end_ids = {row['attempt_id'] for row in ends}
    assert len(start_ids) == len(starts) == len(end_ids) == len(ends) == 39
    assert start_ids == end_ids
    assert sum(row['requests'] for row in rows) == len(starts) <= 40
    account = json.loads((OUTPUT / 'pilot_accounting.json').read_text(encoding='utf-8'))
    prior = json.loads((ROOT / 'runs/spider33_20261022/four_call_diagnostic_r1/report.json').read_text(encoding='utf-8'))
    previous_final_quota = round(prior['remaining_account_usd'] * 500000)
    gap = (previous_final_quota - account['initial']['total_available']) / 500000
    result = {'model_calls': 0, 'official_scores_modified': False, 'historical_answers_merged': False,
        'run_complete': True, 'target_33_percent_verified': False, 'authorized_model_request_maximum': 40,
        'actual_requests_started': len(starts), 'actual_requests_completed': len(ends),
        'unused_requests_not_dispatched_elsewhere': 1,
        'unknown_usage': sum(not row['usage_known'] for row in ends),
        'http_errors': sum(row['http_status'] != 200 for row in ends),
        'observed_run_account_delta_usd': account['observed_spend_usd'],
        'latest_observed_balance_usd': account['final']['total_available'] / 500000,
        'unallocated_account_delta_between_last_probe_and_run_initial_usd': gap,
        'account_gap_interpretation': 'Account snapshot timing or other account activity unresolved; '
            'do not assign it to zero requests, invent per-request prices or infer an API leak.',
        'public_definition': 'external/spider2-upstream/spider2-dbt/examples/tickit002/models/intermediate/users/int_sellers_extracted_from_users.sql',
        'rows': rows}
    destination.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({key: result[key] for key in ('actual_requests_started', 'actual_requests_completed',
        'observed_run_account_delta_usd', 'latest_observed_balance_usd',
        'unallocated_account_delta_between_last_probe_and_run_initial_usd')}))
    for row in rows:
        print(json.dumps({key: row.get(key) for key in ('profile', 'official_correct', 'submitted', 'seconds',
            'public_seller_membership_diagnostic')}))


if __name__ == '__main__':
    main()
