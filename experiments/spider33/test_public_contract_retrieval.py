"""Retrieval is deterministic and bounded, with no label- or task-ID selection."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest


sys.path.insert(0, str(Path(__file__).parent))
spec = importlib.util.spec_from_file_location('public_contract_retrieval', Path(__file__).with_name('public_contract_retrieval.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def document(name, description, **extra):
    return {'name': name, 'path': 'models/schema.yml', 'description': description,
            'has_implementation_in_starting_project': False, **extra}


def test_retrieves_description_beyond_prefix_without_forcing_missing_outputs():
    documents = [document('noise_' + str(index), 'Unrelated payment history') for index in range(30)]
    documents += [document('team_report', 'Team open tasks and average close times'),
                  document('user_report', 'User open tasks and average close times')]
    result = module.retrieve('Report open tasks and average close times for teams and users', documents)
    assert {row['name'] for row in result['documents']} == {'team_report', 'user_report'}
    assert 'NOT a mandatory' in result['scope']


def test_existing_implementation_is_eligible_but_disabled_is_not():
    docs = [document('sales', 'Sales report', has_implementation_in_starting_project=True),
            document('sales_disabled', 'Sales report', declared_disabled=True)]
    assert [row['name'] for row in module.retrieve('sales', docs)['documents']] == ['sales']


def test_character_and_count_budgets_are_actual_serialized_limits():
    docs = [document('sales_' + str(index), 'Sales ' + 'x' * 400) for index in range(10)]
    result = module.retrieve('sales', docs, maximum_characters=1000, maximum_documents=1)
    assert len(result['documents']) == 1
    assert result['encoded_characters'] == len(json.dumps(result['documents'], ensure_ascii=False)) <= 1000
    assert not module.retrieve('sales', docs, maximum_characters=10)['documents']


def test_no_lexical_evidence_returns_no_guessed_contract():
    assert not module.retrieve('worker deployment', [document('sales', 'Revenue history')])['documents']
    assert module.retrieve('sales', [])['documents'] == []


def test_order_independent_ranking_and_plural_word_splitting():
    docs = [document('user_report', 'Open tasks'), document('team_report', 'Open tasks')]
    assert module.retrieve('tasks', docs) == module.retrieve('tasks', list(reversed(docs)))
    assert module.terms('TeamReport_users') == ['team', 'report', 'user']
    with pytest.raises(ValueError):
        module.retrieve('tasks', docs, maximum_characters=-1)
    with pytest.raises(ValueError):
        module.retrieve('tasks', docs, maximum_characters=1)
    assert module.retrieve('tasks', docs, maximum_characters=2)['encoded_characters'] == 2


def test_audit_uses_public_files_without_requiring_gold_resources(tmp_path):
    cohort = tmp_path / 'cohort'
    cohort.mkdir()
    (cohort / 'experiment_manifest.json').write_text('{"task_ids":["example"]}')
    examples = tmp_path / 'benchmark' / 'examples'
    models = examples / 'example' / 'models'
    models.mkdir(parents=True)
    (examples / 'spider2-dbt.jsonl').write_text(json.dumps(
        {'instance_id': 'example', 'instruction': 'Report completed tasks for teams'}) + '\n')
    (models / 'schema.yml').write_text('models:\n- name: team_report\n  description: Completed tasks for teams\n')
    report = module.audit(cohort, examples.parent)
    row = report['rows'][0]['documents'][0]
    assert row['name'] == 'team_report'
    assert len(row['source_sha256']) == 64
    assert report['scoring_metadata_read'] is False
    assert report['model_calls'] == 0
    assert not (examples.parent / 'evaluation_suite').exists()
