"""A correct saved answer must not hide an inconsistent final SQL artifact."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/audit_extraction_cases.py'
spec = importlib.util.spec_from_file_location('extraction_case_audit', SCRIPT)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def test_ieee_missing_values_match_null_but_literal_nan_remains_text():
    assert audit.numeric_normalized_match([{'x': float('nan')}], [{'x': None}], ['x'])
    assert not audit.numeric_normalized_match([{'x': 'NaN'}], [{'x': None}], ['x'])
    assert not audit.numeric_normalized_match([{'x': None}, {'x': None}], [{'x': None}], ['x'])


@pytest.mark.parametrize('tampered', [False, True])
def test_correct_records_are_reexecuted_not_just_rescored(tmp_path, tampered):
    source = tmp_path / 'sales.csv'
    source.write_text('name\nAda\nGrace\n', encoding='utf-8')
    specs = [{'name': 'sales', 'type': 'csv', 'connection_config': {'file_path': str(source)}}]
    gold_sql = "SELECT name FROM sales WHERE name='Ada'"
    case = {'level': 'l0', 'question': 'Find Ada.', 'gold_sql': gold_sql,
            'gold_csv': 'name\nAda\n', 'deliverable_spec': {'required_columns': ['name']}}
    saved = {'task': 'synthetic/l0', 'case_id': 'synthetic', 'level': 'l0', 'correct': True,
             'execution_success': True, 'result_rows': [{'name': 'Ada'}],
             'generated_sql': gold_sql.replace('Ada', 'Grace') if tampered else gold_sql}
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'records.jsonl').write_text(json.dumps(saved) + '\n', encoding='utf-8')
    output = tmp_path / 'audit.json'
    with patch.object(audit, 'load_case', return_value=case), \
            patch.object(audit, 'build_datasource_specs', return_value=specs), \
            patch('sys.argv', ['audit', '--run', str(run), '--bench-root', str(tmp_path), '--output', str(output)]):
        audit.main()
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['stored_score_reproduced']
    assert report['all_sql_results_reproduced'] is not tampered
    assert report['all_replayed_scores_reproduced'] is not tampered
    assert report['model_calls'] == 0
