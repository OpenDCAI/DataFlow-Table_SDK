import hashlib
import json

import pytest

from score_declared_counterfactual import child, prepare_pair


@pytest.fixture
def trial(tmp_path):
    from extraction.spider2_dbt.module_adapter import physical_sql
    artifact = tmp_path / 'module-artifacts'
    captured = artifact / 'module-requests/one.json'
    captured.parent.mkdir(parents=True)
    packet = {'question': 'Return ids', 'required_columns': ['id'], 'model_path': 'models/output.sql',
        'input_aliases': ['items', 'unused_optional'], 'input_scope': 'logical',
        'semantic_context': json.dumps({'untrusted_sql_proposal': 'SELECT id FROM items',
                                       'public_logical_model_context': {}})}
    captured.write_text(json.dumps(packet), encoding='utf-8')
    saved = artifact / 'sql/models/output.sql'
    saved.parent.mkdir(parents=True)
    saved.write_text(physical_sql('SELECT id FROM items', {'items': ('main', 'items')}), encoding='utf-8')
    metadata = {'extraction_module_calls': [{'success': True, 'last_sql': 'SELECT id FROM items',
        'input_scope': {'effective_mode': 'logical', 'requested_inputs': ['items'],
                        'input_catalog': {'selected_candidates': ['unused_optional']}},
        'source_bridge': [{'alias': 'items', 'schema': 'main', 'table': 'items'}],
        'module_request': {'snapshot_path': 'module-requests/one.json',
                           'sha256': hashlib.sha256(captured.read_bytes()).hexdigest()}}],
        'actions': [{'action': 'write_file', 'arguments': {'path': 'models/output.sql'}},
                    {'action': 'run_dbt', 'arguments': {'command': 'run', 'options': ['--select', 'output']},
                     'response': {'success': True}}]}
    (tmp_path / 'summary.json').write_text(json.dumps({'score': 'not used to generate SQL',
                                                     'record': {'metadata': metadata}}), encoding='utf-8')
    return tmp_path


def mutate(trial, change):
    path = trial / 'summary.json'
    value = json.loads(path.read_text(encoding='utf-8'))
    change(value['record']['metadata'])
    path.write_text(json.dumps(value), encoding='utf-8')


def test_pair_freezes_only_captured_sql_without_reading_a_score(trial):
    pair = prepare_pair(trial)
    assert pair['baseline_sql'] == pair['declared_sql']
    assert pair['model_path'] == 'models/output.sql'
    assert pair['required_columns'] == ['id']


def test_unknown_optional_definition_is_not_reconstructed_by_guessing(trial):
    mutate(trial, lambda data: data['extraction_module_calls'][0].update(last_sql='SELECT id FROM unused_optional'))
    with pytest.raises(ValueError, match='optional input'):
        prepare_pair(trial)


def test_saved_artifact_must_match_the_actual_module_sql(trial):
    (trial / 'module-artifacts/sql/models/output.sql').write_text('SELECT 1 AS id', encoding='utf-8')
    with pytest.raises(ValueError, match='Saved final SQL'):
        prepare_pair(trial)


def test_public_packet_cannot_be_replaced_silently(trial):
    (trial / 'module-artifacts/module-requests/one.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='request hash'):
        prepare_pair(trial)


def test_pre_module_dbt_mutations_refuse_approximate_reconstruction(trial):
    mutate(trial, lambda data: data['actions'].insert(0, {'action': 'run_dbt'}))
    with pytest.raises(ValueError, match='Pre-module DBT'):
        prepare_pair(trial)


def test_unarchived_changes_refuse_approximate_reconstruction(trial):
    mutate(trial, lambda data: data['actions'].insert(0,
        {'action': 'write_file', 'arguments': {'path': 'dbt_project.yml'}}))
    with pytest.raises(ValueError, match='unarchived edits'):
        prepare_pair(trial)


def test_dbt_variable_override_does_not_leak_into_reconstruction(trial):
    mutate(trial, lambda data: data['actions'][-1]['arguments']['options'].extend(['--vars', '{a: 1}']))
    with pytest.raises(ValueError, match='path/variable override'):
        prepare_pair(trial)


def test_path_escape_is_refused(tmp_path):
    with pytest.raises(ValueError, match='escaped'):
        child(tmp_path, '../outside')
