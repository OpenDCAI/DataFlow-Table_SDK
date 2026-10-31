"""Zero-model, post-hoc check of a caller-declared contract on saved artifacts.

Never modifies a candidate, generates an answer or replaces its official score.
"""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

import duckdb


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))


def main():
    from tableflow.extraction.core.output_contract import normalize_output_contract, validate_output_contract
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--table', required=True, help='Literal table name, not a SQL expression.')
    parser.add_argument('--contract-json', required=True, help='Explicit diagnostic assertions, not inferred gold conditions.')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    contract = normalize_output_contract(json.loads(args.contract_json))
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a fresh output path inside the project.')
    report = {'model_requests': 0, 'model_api_cost_usd': 0, 'posthoc_only': True,
        'official_scores_modified': False, 'generation_inputs_modified': False,
        'scope': 'Caller-selected public-field diagnostic assertions, NOT an official rescore or a new success.',
        'contract': contract, 'table': args.table, 'rows': []}
    quoted = '"' + args.table.replace('"', '""') + '"'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        for summary_path in sorted((args.run / 'pilot').glob('*/trial/summary.json')):
            summary = json.loads(summary_path.read_text(encoding='utf-8'))
            folder = summary_path.parent / 'submission' / summary['task_id']
            database = (folder / Path(summary['record']['answer_or_path']).name).resolve()
            if not database.is_relative_to(folder.resolve()) or not database.is_file():
                raise ValueError('No isolated saved candidate database.')
            started = time.perf_counter()
            with duckdb.connect(str(database), read_only=True,
                                config={'enable_external_access': 'false', 'threads': '1'}) as db:
                cursor = db.execute('SELECT * FROM ' + quoted)
                columns = [row[0] for row in cursor.description]
                rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
            check = validate_output_contract({'data': rows, 'columns': columns, 'row_count': len(rows)}, contract)
            report['rows'].append({'task_id': summary['task_id'], 'profile': summary['profile'],
                'official_correct_unchanged': summary['score']['correct'],
                'summary_sha256': hashlib.sha256(summary_path.read_bytes()).hexdigest(),
                'elapsed_seconds_including_read': time.perf_counter() - started,
                'contract_validation': check})
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'official_scores_modified': False,
        'rows': [{'profile': row['profile'], 'validation': row['contract_validation']['status'],
                  'official_correct': row['official_correct_unchanged']} for row in report['rows']]}))


if __name__ == '__main__':
    main()
