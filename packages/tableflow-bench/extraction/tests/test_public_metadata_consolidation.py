from copy import deepcopy
from pathlib import Path
import sys

import pytest
import yaml


sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
import consolidate_public_metadata as consolidation


def project(tmp_path):
    root = tmp_path / 'project'
    models = root / 'models'
    models.mkdir(parents=True)
    full = {'version': 2, 'models': [{'name': 'daily', 'description': 'Daily amounts',
            'columns': [{'name': 'id'}, {'name': 'amount'}]}], 'sources': [{'name': 'raw'}]}
    tests = {'version': 2, 'models': [{'name': 'daily', 'columns': [{'name': 'id', 'tests': ['unique']}]},
                                     {'name': 'unrelated', 'description': 'Keep unchanged'}]}
    for name, content in [('docs.yml', full), ('schema.yml', tests)]:
        (models / name).write_text(yaml.safe_dump(content, sort_keys=False), encoding='utf-8')
    (models / 'daily.sql').write_text('select id,amount from invoices', encoding='utf-8')
    return root, full, tests


def test_merge_is_lossless_and_idempotent(tmp_path):
    root, full, tests = project(tmp_path)
    sql = (root / 'models/daily.sql').read_bytes()
    prepared = consolidation.plan(root)
    assert prepared['models'][0]['status'] == 'compatible_fragments'
    assert len(prepared['files']) == 2
    audit = tmp_path / 'audit'
    receipt = consolidation.apply(root, prepared, audit)
    assert receipt['status'] == 'applied'
    result = yaml.safe_load((root / 'models/docs.yml').read_text())
    assert result['sources'] == full['sources']
    assert result['models'][0]['columns'][0]['tests'] == ['unique']
    other = yaml.safe_load((root / 'models/schema.yml').read_text())
    assert other['models'] == [tests['models'][1]]
    assert (root / 'models/daily.sql').read_bytes() == sql
    assert consolidation.plan(root)['files'] == []
    assert (audit / 'original/models/schema.yml').is_file()


def test_conflicting_descriptions_are_not_selected(tmp_path):
    root, _, _ = project(tmp_path)
    file = root / 'models/schema.yml'
    data = yaml.safe_load(file.read_text())
    data['models'][0]['description'] = 'Monthly amounts'
    file.write_text(yaml.safe_dump(data), encoding='utf-8')
    prepared = consolidation.plan(root)
    assert prepared['files'] == []
    assert prepared['models'][0]['status'] == 'ambiguous'


@pytest.mark.parametrize('invalid', ['models: []\nmodels: []\n', 'a: &x [1,2]\nb: *x\n', '{{ dynamic_yaml }}',
                                    '# {% if var("x") %}\nmodels: []\n# {% endif %}\n'])
def test_duplicate_keys_templates_and_anchors_are_not_rewritten(tmp_path, invalid):
    root, _, _ = project(tmp_path)
    file = root / 'models/schema.yml'
    file.write_text(invalid, encoding='utf-8')
    before = file.read_bytes()
    prepared = consolidation.plan(root)
    assert prepared['files'] == []
    assert prepared['diagnostics']
    assert file.read_bytes() == before


def test_stale_input_and_changed_plan_are_rejected(tmp_path):
    root, _, _ = project(tmp_path)
    prepared = consolidation.plan(root)
    broken = deepcopy(prepared)
    broken['files'][0]['content'] += '# changed\n'
    with pytest.raises(consolidation.UnsafeMetadata, match='output hash'):
        consolidation.apply(root, broken, tmp_path / 'audit')
    (root / 'models/docs.yml').write_text('models: []', encoding='utf-8')
    with pytest.raises(consolidation.UnsafeMetadata, match='changed after planning'):
        consolidation.apply(root, prepared, tmp_path / 'audit')


def test_outside_model_path_and_internal_backup_rejected(tmp_path):
    root, _, _ = project(tmp_path)
    prepared = consolidation.plan(root)
    with pytest.raises(consolidation.UnsafeMetadata, match='outside'):
        consolidation.apply(root, prepared, root / 'backup')
    prepared['files'][0]['path'] = '../outside.yml'
    with pytest.raises(consolidation.UnsafeMetadata, match='Unsafe'):
        consolidation.apply(root, prepared, tmp_path / 'audit')


def test_partial_write_failure_rolls_back_exact_bytes(tmp_path, monkeypatch):
    root, _, _ = project(tmp_path)
    prepared = consolidation.plan(root)
    before = {file: file.read_bytes() for file in (root / 'models').glob('*.yml')}
    original = consolidation._replace
    calls = []
    def fail_second(path, data):
        calls.append(path)
        if len(calls) == 2: raise OSError('injected write failure')
        original(path, data)
    monkeypatch.setattr(consolidation, '_replace', fail_second)
    with pytest.raises(OSError, match='injected'):
        consolidation.apply(root, prepared, tmp_path / 'audit')
    assert all(file.read_bytes() == data for file, data in before.items())


def test_replay_submission_uses_supported_official_file_type(tmp_path, monkeypatch):
    import json
    from replay_metadata_consolidation import submission_metadata
    from extraction.spider2_dbt import score
    root, submission = tmp_path / 'official', tmp_path / 'submission'
    gold = root / 'evaluation_suite/gold/spider2_eval.jsonl'
    gold.parent.mkdir(parents=True)
    gold.write_text(json.dumps({'instance_id': 'sample', 'evaluation': {
        'func': 'duckdb_match', 'parameters': {'gold': 'gold.duckdb'}}}) + '\n', encoding='utf-8')
    candidate = submission / 'sample/candidate.duckdb'
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b'fixture')
    (submission / 'results_metadata.jsonl').write_text(
        json.dumps(submission_metadata('sample', candidate.name)) + '\n', encoding='utf-8')
    monkeypatch.setattr(score, '_load_matcher', lambda root: lambda *args, **kwargs: True)
    result = score.score_submission(spider2_dbt_root=root, submission_dir=submission)
    assert result['rows'] == [{'instance_id': 'sample', 'score': 1, 'error': None}]


@pytest.mark.parametrize('enabled', [False, True])
def test_normalization_precedes_real_public_worklist_without_model_calls(tmp_path, monkeypatch, enabled):
    from unittest.mock import patch
    from public_model_worklist import worklist
    from worklist_contract_fragments import CompatibleContractWorklistGenerator
    from worklist_consolidated_metadata import ConsolidatedMetadataWorklistGenerator
    root, _, _ = project(tmp_path)
    (root / 'models/daily.sql').unlink()
    (root / 'models/unrelated.sql').write_text('select 1 as id', encoding='utf-8')
    (root / 'dbt_project.yml').write_text('name: sample\nversion: 1\nmodel-paths: [models]\n', encoding='utf-8')
    before = {file: file.read_bytes() for file in (root / 'models').glob('*.yml')}
    agent = object.__new__(ConsolidatedMetadataWorklistGenerator)
    agent.artifact_dir = tmp_path / 'artifacts'
    agent.runtime_metadata = {}
    agent.consolidate_public_metadata_enabled = enabled
    budget = {'limit': 20, 'used': 0}
    agent.request_budget_state = budget
    monkeypatch.setattr(CompatibleContractWorklistGenerator, 'run',
                        lambda self, task, *, workspace: worklist(workspace))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No model/HTTP allowed')):
        result = agent.run(None, workspace=root)
    assert result['status'] == ('candidate_worklist' if enabled else 'unsupported'), result
    assert agent.request_budget_state == budget == {'limit': 20, 'used': 0}
    assert not (root / 'models/daily.sql').exists()
    if enabled:
        assert agent.runtime_metadata['public_metadata_consolidation']['status'] == 'applied'
        assert result['models'][0]['column_names'] == ['id', 'amount']
    else:
        assert all(file.read_bytes() == content for file, content in before.items())
