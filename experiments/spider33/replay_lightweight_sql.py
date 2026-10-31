"""Re-execute all saved lightweight candidates. No new generation or paid calls."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from tableflow.extraction.core.native_engine import execute_native_sql, _rows_from_dataframe
from tableflow.extraction.core.output_contract import validate_output_contract
from tableflow_bench.extraction.hdrbench import build_datasource_specs, compare_result, load_case


def replay(run, bench, *, check_public_columns=False):
    records = [json.loads(line) for line in (run / 'records.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    tasks = [row['task'] for row in records]
    if len(tasks) != len(set(tasks)):
        raise ValueError('Explicit one-candidate-per-task input required; no best-of attempts.')
    rows = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        for record in records:
            case = load_case(bench / record['case_id'] / 'variants/A', record['level'])
            sql = record.get('generated_sql')
            result = {'task': record['task'], 'previous_correct': record['correct'],
                      'sql_sha256': hashlib.sha256(str(sql).encode()).hexdigest(), 'executed': False, 'correct': False}
            try:
                if not sql:
                    raise ValueError('No saved SQL candidate')
                frame = execute_native_sql(build_datasource_specs(case), sql)
                result.update(executed=True, rows=len(frame), correct=bool(compare_result(
                    frame.to_dict(orient='records'), case['gold_csv'], case['deliverable_spec'])['match']))
                if check_public_columns:
                    # The contract is derived solely from the public delivery
                    # interface, never gold data or the observed score.
                    manifest = bench / record['case_id'] / 'variants/A/manifest_public.json'
                    public = json.loads(manifest.read_text(encoding='utf-8'))
                    contract = {'required_columns': public['deliverable_spec']['required_columns'],
                                'case_sensitive_columns': False}
                    checked = validate_output_contract({'columns': list(frame.columns),
                        'data': _rows_from_dataframe(frame), 'row_count': len(frame)}, contract)
                    result.update(public_manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                                  public_column_contract=checked)
            except Exception as error:
                result['execution_error_type'] = type(error).__name__
            rows.append(result)
    checked = [row for row in rows if 'public_column_contract' in row]
    return {'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
            'tasks': len(rows), 'executed': sum(row['executed'] for row in rows),
            'correct_saved_candidates': sum(row['correct'] for row in rows),
            'regressions': [row['task'] for row in rows if row['previous_correct'] and not row['correct']],
            'improvements': [row['task'] for row in rows if not row['previous_correct'] and row['correct']],
            'record_file_sha256': hashlib.sha256((run / 'records.jsonl').read_bytes()).hexdigest(),
            'public_columns_checked': len(checked),
            'public_column_false_alarms_on_correct_saved_sql': [row['task'] for row in checked
                if row['correct'] and row['public_column_contract']['status'] not in {'passed', 'not_applicable'}],
            'public_column_alarms_on_wrong_saved_sql': [row['task'] for row in checked
                if not row['correct'] and row['public_column_contract']['status'] == 'violated'],
            'scope': 'Current execution engine on the same saved SQL, not current model or end-to-end accuracy.',
            'rows': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--check-public-columns', action='store_true')
    args = parser.parse_args()
    report = replay(args.run, args.bench_root, check_public_columns=args.check_public_columns)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
