"""Identity drift diagnostics never infer that a new helper is wrong."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
from audit_module_target_bindings import audit


def test_audit_reads_only_public_metadata_and_saved_module_inputs(tmp_path):
    root = tmp_path / 'public'
    workspace = root / 'examples/sample'
    models = workspace / 'models'
    models.mkdir(parents=True)
    (models / 'schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: id\n', encoding='utf-8')
    (models / 'existing.sql').write_text('SELECT 1 AS id', encoding='utf-8')
    segment = tmp_path / 'run'
    snapshots = segment / 'paid_controller/sample__enhanced/trial/module-artifacts/module-requests'
    snapshots.mkdir(parents=True)
    for name in ('report', 'existing', 'helper'):
        packet = {'model_path': 'models/' + name + '.sql', 'required_columns': None,
                  'semantic_context': json.dumps({'public_model_contract': {}})}
        (snapshots / (name + '.json')).write_text(json.dumps(packet), encoding='utf-8')
    job = {'valid_outcome': True, 'task_id': 'sample', 'segment': str(segment), 'id': 'sample__enhanced'}
    result = audit({'jobs': [job], 'fixed_denominator': 1, 'valid_outcomes': 1}, root)
    assert result['counts'] == {'existing_public_sql_without_contract': 1, 'new_model_identity': 1, 'declared_public_model': 1}
    assert result['tasks_with_new_identities'] == ['sample']
    assert not result['gold_used'] and not result['predictions_modified']
    assert all('score' not in row for row in result['rows'])
    assert 'legitimate' in result['interpretation']


def test_unfinished_jobs_are_not_read_or_classified(tmp_path):
    result = audit({'jobs': [{'valid_outcome': False}], 'fixed_denominator': 1, 'valid_outcomes': 0}, tmp_path)
    assert result['rows'] == []
