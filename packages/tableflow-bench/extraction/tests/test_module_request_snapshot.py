"""Record the real module boundary without extra model calls or old-file edits."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from tableflow.extraction import ExtractionEntry

ROOT = Path(__file__).resolve().parents[4]


def setup_project(tmp_path):
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    with duckdb.connect(str(workspace / 'example.duckdb')) as db:
        db.execute('CREATE TABLE customers AS SELECT 1 AS id')
    (workspace / 'dbt_project.yml').write_text('name: sample\n')
    (workspace / 'models/report.yml').write_text(
        'models:\n  - name: report\n    description: Return customer identifiers.\n'
        '    columns:\n      - name: customer_id\n')
    return workspace


def generator(tmp_path, artifacts):
    instance = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='not-for-artifacts',
        dbt_executable='dbt', source_root=ROOT / 'src', artifact_dir=artifacts)
    instance._objective = 'List customer identifiers.'
    return instance


def test_snapshot_matches_exact_entry_arguments_before_failure_and_is_durable(tmp_path):
    workspace = setup_project(tmp_path)
    artifacts = tmp_path / 'artifacts'
    instance = generator(tmp_path, artifacts)

    def extract(entry, **kwargs):
        record = instance.module_calls[-1]['module_request']
        raw = (artifacts / record['snapshot_path']).read_text(encoding='utf-8')
        assert hashlib.sha256(raw.encode()).hexdigest() == record['sha256']
        packet = json.loads(raw)
        assert packet['question'] == kwargs['question']
        assert packet['required_columns'] == kwargs['required_columns'] == ['customer_id']
        assert packet['semantic_context'] == kwargs['semantic_context']
        assert packet['output_contract_options'] == {}
        assert 'not-for-artifacts' not in raw
        # The formal connector supplies the agent's proposal as explicitly
        # untrusted reference context; snapshot that boundary without changing it.
        assert json.loads(packet['semantic_context'])['untrusted_sql_proposal'] == 'SELECT wrong_proposed_answer FROM customers'
        assert packet['input_aliases'] == ['customers']
        raise RuntimeError('offline injected failure')

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(ExtractionEntry, 'extract', new=extract), pytest.raises(RuntimeError, match='injected'):
        instance._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT wrong_proposed_answer FROM customers'})
    record = instance.module_calls[-1]
    assert record['status'] == 'error'
    assert len(list((artifacts / 'module-requests').glob('*.json'))) == 1
    assert not (workspace / 'models/report.sql').exists()


def test_fresh_generator_reusing_artifacts_never_overwrites_a_snapshot(tmp_path):
    workspace = setup_project(tmp_path)
    artifacts = tmp_path / 'artifacts'
    reply = {'success': False, 'error': 'offline rejection'}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(ExtractionEntry, 'extract', return_value=reply) as model:
        first = generator(tmp_path, artifacts)
        first._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT id FROM customers'})
        old = {file.name: file.read_bytes() for file in (artifacts / 'module-requests').glob('*.json')}
        second = generator(tmp_path, artifacts)
        second._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT id FROM customers'})
        assert model.call_count == 2
    assert len(list((artifacts / 'module-requests').glob('*.json'))) == 2
    assert all((artifacts / 'module-requests' / name).read_bytes() == content for name, content in old.items())
    assert first.module_calls[0]['module_request']['sha256'] == second.module_calls[0]['module_request']['sha256']


def test_no_artifact_directory_still_records_small_boundary_metadata(tmp_path):
    workspace = setup_project(tmp_path)
    instance = generator(tmp_path, None)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(ExtractionEntry, 'extract', return_value={'success': False, 'error': 'offline'}):
        instance._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT id FROM customers'})
    record = instance.module_calls[-1]['module_request']
    assert record['required_columns'] == ['customer_id']
    assert record['snapshot_path'] is None
