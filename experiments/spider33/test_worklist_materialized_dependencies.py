import json
from unittest.mock import patch

import duckdb
import pytest

from test_worklist_declared_dependencies import configure
from public_model_worklist import worklist
from worklist_materialized_dependencies import MaterializedDependenciesWorklistGenerator, prepare_ancestors
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


def engine(workspace, *, fault=None):
    def execute(root, arguments):
        assert root == workspace
        target = workspace / 'target'
        target.mkdir(exist_ok=True)
        if arguments['command'] == 'parse':
            if fault == 'parse':
                return {'success': False, 'validation_success': False}
            nodes = {'model.dimension': {'name': 'customer_dimension', 'schema': 'main',
                'resource_type': 'model', 'raw_code': 'select name from customers', 'depends_on': {'nodes': ['source.raw']}}}
            (target / 'manifest.json').write_text(json.dumps({'metadata': {'invocation_id': 'parse'}, 'nodes': nodes,
                'sources': {'source.raw': {'name': 'customers', 'resource_type': 'source'}}}))
        elif '--exclude' in arguments.get('options', []):
            manifest = json.loads((target / 'manifest.json').read_text())
            manifest['metadata']['invocation_id'] = 'run'
            (target / 'manifest.json').write_text(json.dumps(manifest))
            with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
                db.execute('CREATE TABLE customer_dimension AS SELECT * FROM customers')
                if fault == 'rows':
                    db.execute("UPDATE customers SET name='changed'")
                if fault == 'schema':
                    db.execute('ALTER TABLE customers ALTER COLUMN name TYPE INTEGER USING 1')
            (target / 'run_results.json').write_text(json.dumps({'metadata': {'invocation_id': 'bad' if fault == 'receipt' else 'run'},
                'results': [{'unique_id': 'model.dimension', 'status': 'success'}]}))
        return {'success': True, 'validation_success': True}
    return execute


def test_full_real_entry_loop_consumes_computed_inputs_without_outer_drafts(tmp_path):
    workspace, generator, task = configure(tmp_path)
    generator = MaterializedDependenciesWorklistGenerator(**{
        key: getattr(generator, key) for key in ('model', 'api_base', 'api_key', 'dbt_executable',
            'source_root', 'artifact_dir', 'module_generation_mode', 'module_context_mode', 'max_turns',
            'completion_grace_turns', 'transport_retries')}, module_input_mode='logical', agent_mode='project_actions')
    generator.request_budget_state = {'limit': 20, 'used': 0}

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        assert [table['name'] for table in packet['tables']] == ['customer_dimension']
        context = json.loads(packet['semantic_context'])
        assert context['untrusted_sql_proposal'] is None
        return {'content': '{"sql":"select name from customer_dimension"}', 'usage': {}}

    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(generator, '_run_dbt', side_effect=engine(workspace)) as dbt,
          patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as native,
          patch.object(generator, '_request_action_once', return_value=(
              {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {})) as planner):
        result, _, history = generator.run(task, workspace=workspace)
    assert result == 'models/report_0.sql'
    assert native.call_count == 2 and planner.call_count == 1 and dbt.call_count == 3
    assert generator.request_budget_state == {'limit': 20, 'used': 0}
    assert generator.module_input_mode == 'logical'
    assert generator.runtime_metadata['public_ancestor_preparation']['status'] == 'prepared'
    assert [row['action'] for row in history] == ['write_file', 'write_file', 'run_dbt']


@pytest.mark.parametrize('fault', ['rows', 'schema', 'receipt', 'parse'])
def test_failed_or_mutating_preparation_restores_original_database(tmp_path, fault):
    workspace, _, _ = configure(tmp_path)
    result = prepare_ancestors(workspace, worklist(workspace), workspace / 'sample.duckdb', engine(workspace, fault=fault))
    assert result['status'] == 'unsupported' and result['original_database_restored'] is True
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert db.execute('select name from customers').fetchall() == [('A',)]
        assert db.execute("select count(*) from information_schema.tables where table_name='customer_dimension'").fetchone()[0] == 0


def test_missing_prerequisite_is_not_fabricated(tmp_path):
    workspace, _, _ = configure(tmp_path)
    (workspace / 'models/customer_dimension.sql').unlink()
    execute = engine(workspace)
    with patch('worklist_materialized_dependencies.ancestor_closure', side_effect=AssertionError('No closure may be assumed')):
        result = prepare_ancestors(workspace, worklist(workspace), workspace / 'sample.duckdb', execute)
    assert result['status'] == 'unsupported'
    assert not (workspace / 'target').exists()
