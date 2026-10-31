"""No-provider proof that DBT model writes really traverse the product entry."""

from pathlib import Path
import importlib.util
import os
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pytest
import requests

from extraction.spider2_dbt.module_adapter import (
    ModuleDbtGenerator, export_sources, physical_sql, prepare_module_workspace, public_project_context,
    semantic_documentation,
    promote_source_binding,
)
from extraction.spider2_dbt.models import Spider2DbtTask
from extraction.spider2_dbt.runner import OurDbtGenerator
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


ROOT = Path(__file__).resolve().parents[4]


def make_database(workspace):
    workspace.mkdir()
    with duckdb.connect(str(workspace / 'sample.duckdb')) as connection:
        connection.execute("CREATE TABLE customers AS SELECT i AS customer_id, 'Person '||i AS name FROM range(150) t(i)")
        connection.execute('CREATE TABLE sales AS SELECT 1 AS customer_id, 12.5 AS amount')


def test_data_bridge_keeps_all_rows_and_actual_entity_names(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    specs, bindings, evidence = export_sources(workspace, tmp_path / 'cache')
    assert set(bindings) == {'customers', 'sales'}
    assert all(row['roundtrip_mismatches'] == 0 for row in evidence)
    source = next(spec for spec in specs if spec['name'] == 'customers')
    with duckdb.connect() as connection:
        assert connection.execute('SELECT count(*) FROM read_parquet(?)', [source['connection_config']['file_path']]).fetchone()[0] == 150


def test_scope_aware_source_rebinding_preserves_ctes():
    sql = 'WITH ranked AS (SELECT c.name FROM customers c) SELECT name FROM ranked'
    result = physical_sql(sql, {'customers': ('main', 'customers')})
    assert '"main"."customers" AS c' in result
    assert 'FROM ranked' in result
    with pytest.raises(ValueError, match='Unexposed'):
        physical_sql('SELECT * FROM hidden_answer', {})
    assert '"warehouse"."customers"' in physical_sql(
        'SELECT name FROM main.customers', {'customers': ('warehouse', 'customers')})


@pytest.mark.parametrize('function,expected', [('generate_series(1,3)', [(1,), (2,), (3,)]),
                                               ('range(1,3)', [(1,), (2,)])])
def test_pure_series_functions_are_computation_not_unexposed_sources(function, expected):
    sql = physical_sql('SELECT i FROM ' + function + ' AS series(i)', {})
    with duckdb.connect() as database:
        assert database.execute(sql).fetchall() == expected


def test_correlated_date_series_preserves_cte_names_and_exposed_source_binding():
    sql = '''WITH bounds AS (
        SELECT start_day,end_day FROM dates
    ) SELECT d FROM bounds b,
        generate_series(CAST(b.start_day AS TIMESTAMP),CAST(b.end_day AS TIMESTAMP),INTERVAL '1' DAY) AS s(d)
        ORDER BY d'''
    rewritten = physical_sql(sql, {'dates': ('main', 'real_dates')})
    with duckdb.connect() as database:
        database.execute("CREATE TABLE real_dates AS SELECT DATE '2026-01-01' AS start_day, DATE '2026-01-03' AS end_day")
        assert len(database.execute(rewritten).fetchall()) == 3
    assert '"main"."real_dates"' in rewritten and 'FROM bounds' in rewritten


@pytest.mark.parametrize('sql', [
    "SELECT * FROM read_csv_auto('secret.csv')", "SELECT * FROM read_parquet('https://example.invalid/data')",
    'SELECT * FROM hidden_table', "SELECT * FROM arbitrary_macro(1)",
    "SELECT * FROM generate_series(getenv('SECRET'),3)",
    'SELECT * FROM generate_series((SELECT MAX(id) FROM hidden_table),3)',
])
def test_series_support_does_not_authorize_external_or_unknown_sources(sql):
    with pytest.raises(ValueError):
        physical_sql(sql, {})


def test_public_file_sources_are_complete_and_rebound_to_relative_project_paths(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'data').mkdir()
    (workspace / 'data/observations.csv').write_text('reading\n10\n20\n30\n', encoding='utf-8')
    (workspace / 'target').mkdir()
    (workspace / 'target/private_cache.json').write_text('{"hidden":1}', encoding='utf-8')
    _, bindings, evidence = export_sources(workspace, tmp_path / 'cache')
    assert bindings['observations'] == ('file:read_csv_auto', 'data/observations.csv')
    assert 'private_cache' not in bindings
    assert next(row['rows'] for row in evidence if row['alias'] == 'observations') == 3
    result = physical_sql('SELECT reading FROM observations', bindings)
    assert "READ_CSV_AUTO('data/observations.csv')" in result


def test_unreadable_csv_is_explicitly_unavailable_without_losing_other_sources(tmp_path):
    from extraction.spider2_dbt.module_context import module_documentation
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'data').mkdir()
    bad = workspace / 'data/a_bad.csv'
    original = b'id,label\n1,\xff\n'
    bad.write_bytes(original)
    (workspace / 'data/z_good.csv').write_text('value\n10\n20\n')
    unavailable = []
    specs, bindings, evidence = export_sources(workspace, tmp_path / 'cache', unavailable_files=unavailable)
    assert set(bindings) == {'customers', 'sales', 'z_good'}
    assert all(row['roundtrip_mismatches'] == 0 for row in evidence)
    assert next(row['rows'] for row in evidence if row['alias'] == 'customers') == 150
    assert unavailable[0]['path'] == 'data/a_bad.csv' and unavailable[0]['error_type'] == 'InvalidInputException'
    assert bad.read_bytes() == original
    assert 'data/a_bad.csv' in module_documentation({}, bindings, '', unavailable_public_sources=unavailable)
    assert len(specs) == 3


def test_unreadable_csv_cannot_be_silently_omitted_without_a_diagnostic_collector(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'bad.csv').write_bytes(b'id,label\n1,\xff\n')
    with pytest.raises(duckdb.InvalidInputException):
        export_sources(workspace, tmp_path / 'cache')


def test_existing_python_model_is_not_shadowed_by_a_raw_sql_binding(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/customers.py').write_text('def model(dbt, session):\n    return session.table("customers")\n')
    (workspace / 'models/report.sql').write_text("SELECT * FROM {{ ref('customers') }}")
    prep = prepare_module_workspace(workspace)
    assert prep['raw_source_bindings'] == []
    assert not (workspace / 'models/_tableflow_source_bindings/customers.sql').exists()


@pytest.mark.parametrize('reference', ["ref('customers')", "table=ref('customers')"])
def test_introspection_binding_is_a_private_view_without_replacing_source(tmp_path, reference):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/report.sql').write_text(
        "SELECT {{ dbt_utils.get_column_values(" + reference + ", 'name') }}")
    prep = prepare_module_workspace(workspace)
    binding = prep['raw_source_bindings'][0]
    assert binding['policy'] == 'existing_raw_relation_introspectable_view'
    alias = binding['relation_alias']
    assert alias != 'customers'
    text = (workspace / binding['path']).read_text()
    assert "materialized='view'" in text
    with duckdb.connect(str(workspace / 'sample.duckdb')) as connection:
        connection.execute('CREATE VIEW "' + alias + '" AS SELECT * FROM customers')
        assert connection.execute('SELECT count(*) FROM customers').fetchone() == (150,)
    _, bindings, evidence = export_sources(workspace, tmp_path / 'cache', owned_relation_aliases={alias})
    assert set(bindings) == {'customers', 'sales'}
    assert all(row['roundtrip_mismatches'] == 0 for row in evidence)
    target = workspace / 'models/new/customers.sql'
    target.parent.mkdir()
    target.write_text('SELECT * FROM main.customers')
    assert len(promote_source_binding(workspace, target, prep)) == 1
    assert not (workspace / binding['path']).exists()


def test_new_real_model_retires_only_its_harness_owned_passthrough(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/report.sql').write_text("SELECT * FROM {{ ref('customers') }}")
    prep = prepare_module_workspace(workspace)
    binding = workspace / 'models/_tableflow_source_bindings/customers.sql'
    assert binding.exists()
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                                  dbt_executable='dbt', source_root=ROOT / 'src')
    generator._objective = 'List customers.'
    generator.runtime_metadata['workspace_preparation'] = prep
    reply = {'content': '{"sql":"SELECT name FROM customers"}',
             'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}}
    with patch.object(OpenAISQLAgent, '_chat', return_value=reply):
        result = generator._write(workspace, {'path': 'models/dim/customers.sql', 'content': 'SELECT 1'})
    assert result['success'] and not binding.exists()
    assert (workspace / 'models/dim/customers.sql').exists()
    assert len(generator.runtime_metadata['source_binding_promotions']) == 1
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as connection:
        assert connection.execute('SELECT count(*) FROM customers').fetchone()[0] == 150


def test_source_binding_promotion_refuses_modified_or_unowned_files(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/report.sql').write_text("SELECT * FROM {{ ref('customers') }}")
    prep = prepare_module_workspace(workspace)
    target = workspace / 'models/customers.sql'
    target.write_text('SELECT 1')
    binding = workspace / 'models/_tableflow_source_bindings/customers.sql'
    binding.write_text('SELECT 2 -- independently modified')
    with pytest.raises(ValueError, match='modified'):
        promote_source_binding(workspace, target, prep)
    assert binding.read_text() == 'SELECT 2 -- independently modified'
    assert promote_source_binding(workspace, target, {}) == []
    with pytest.raises(ValueError, match='isolated workspace'):
        promote_source_binding(workspace, tmp_path / 'outside.sql', prep)


def test_serial_scoring_policy_is_scoped_and_does_not_patch_product_duckdb(tmp_path, monkeypatch):
    from extraction.spider2_dbt.score import _load_matcher
    suite = tmp_path / 'evaluation_suite'
    suite.mkdir()
    code = ('import duckdb\ndef duckdb_match(*args, **kwargs):\n'
            '    with duckdb.connect(":memory:") as con:\n'
            '        return con.execute("SELECT current_setting(\'threads\')").fetchone()[0]\n')
    file = suite / 'eval_utils.py'
    file.write_text(code)
    original = duckdb.connect
    monkeypatch.setenv('SPIDER2_DBT_SCORER_THREADS', '1')
    matcher = _load_matcher(tmp_path)
    assert matcher() == 1 and duckdb.connect is original
    assert file.read_text() == code
    monkeypatch.delenv('SPIDER2_DBT_SCORER_THREADS')
    assert _load_matcher(tmp_path).__globals__['duckdb'] is duckdb


def test_scoring_policy_rejects_nonpositive_connection_threads(tmp_path, monkeypatch):
    from extraction.spider2_dbt.score import _load_matcher
    suite = tmp_path / 'evaluation_suite'
    suite.mkdir()
    (suite / 'eval_utils.py').write_text('import duckdb\ndef duckdb_match(*args, **kwargs): return 1\n')
    monkeypatch.setenv('SPIDER2_DBT_SCORER_THREADS', '0')
    with pytest.raises(ValueError, match='positive'):
        _load_matcher(tmp_path)


def test_fails_closed_before_model_call_when_product_source_is_wrong(tmp_path):
    with patch('requests.post', side_effect=AssertionError('No API call')), pytest.raises(RuntimeError, match='Wrong product entry'):
        ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                           dbt_executable='dbt', source_root=tmp_path)


@pytest.mark.parametrize('profile', ['control', 'enhanced'])
def test_sql_write_calls_real_public_entry_and_records_product_path(tmp_path, profile):
    workspace = tmp_path / 'project'
    make_database(workspace)
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile=profile)
    generator._objective = 'List customers.'
    reply = {'content': '{"sql":"SELECT name FROM customers"}',
             'usage': {'input_tokens': 20, 'output_tokens': 5, 'total_tokens': 25}}
    with patch.object(OpenAISQLAgent, '_chat', return_value=reply) as model:
        result = generator._write(workspace, {'path': 'models/output.sql', 'content': 'SELECT wrong FROM nope'})
    assert model.call_count == 1
    assert result['module_invoked'] and result['success']
    assert '"main"."customers"' in (workspace / 'models/output.sql').read_text()
    record = generator.runtime_metadata['extraction_module_calls'][0]
    assert record['success'] and record['profile'] == profile
    assert Path(record['entry_file']) == ROOT / 'src/tableflow/extraction/extraction_entry.py'


def test_referenced_public_docs_reach_the_real_native_generation_request(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/report.yml').write_text(
        "models:\n  - name: report\n    description: \"{{ doc('customer_definition') }}\"\n"
        "    columns:\n      - name: name\n")
    definition = 'Return the original legal name of each customer; never replace it with a shortened name.'
    (workspace / 'models/docs.md').write_text('{% docs customer_definition %}' + definition + '{% enddocs %}')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src')
    generator._objective = 'List customer names.'
    def chat(messages, **kwargs):
        import json
        from tableflow.extraction.core.contract_candidates import requirement_texts
        user = messages[1]['content']
        assert definition in user
        assert 'referenced_documentation' in user
        packet = generator.module_calls[0]['documentation_context']
        assert packet['blocks'][0]['name'] == 'customer_definition'
        # The expanded business description is also usable as a cited requirement.
        assert definition in requirement_texts('', json.dumps({'blocks': [{'description': definition}]}))
        return {'content': '{"sql":"SELECT name FROM customers"}', 'usage': {}}
    with patch.object(OpenAISQLAgent, '_chat', side_effect=chat):
        result = generator._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT name FROM customers'})
    assert result['success']


def test_project_exit_without_module_use_is_not_a_valid_module_run(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                                   dbt_executable='dbt', source_root=ROOT / 'src')
    task = Spider2DbtTask.from_mapping({'instance_id': 'synthetic', 'instruction': 'List customers.', 'type': 'DBT'})
    with patch.object(OurDbtGenerator, 'run', return_value=('sample.duckdb', {}, [])), \
            pytest.raises(RuntimeError, match='No public ExtractionEntry'):
        generator.run(task, workspace=workspace)


def test_request_budget_is_shared_by_project_and_module_requests_before_dispatch(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('spider_module_budget', path)
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)
    generator = SimpleNamespace(runtime_metadata={})
    response = requests.Response()
    response.status_code = 200
    with patch.dict(os.environ, {'BIRD_API_BASE': 'https://offline.invalid/v1'}), \
            patch('requests.sessions.Session.request', return_value=response) as transport:
        state = trial.install_budget(2, generator, tmp_path)
        requests.post('https://offline.invalid/v1/chat/completions', json={'role': 'project'})
        requests.post('https://offline.invalid/v1/chat/completions', json={'role': 'module'})
        denied = requests.post('https://offline.invalid/v1/chat/completions', json={'role': 'module'})
        assert transport.call_count == 2 and state['used'] == 2
        assert denied.status_code == 400
        assert generator.runtime_metadata['step_budget_exhausted']
        assert (tmp_path / 'budget_exhausted.json').is_file()


def test_missing_task_model_is_not_misclassified_as_a_broken_dbt_environment():
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('spider_preflight_parse', path)
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)
    assert trial.classify_parse(0, '') == 'parsed'
    assert trial.classify_parse(2, "Compilation Error: depends on a node named 'result' which was not found") == 'task_missing_models'
    assert trial.classify_parse(2, 'Failed to read package: No dbt_project.yml found') == 'environment_failure'
    assert trial.classify_parse(2, 'Unknown error') == 'unclassified_failure'


def test_public_metadata_parse_error_requires_a_real_project_file_and_loaded_adapter(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('public_metadata_preflight', path)
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)
    file = tmp_path / 'models/report/report.yml'
    file.parent.mkdir(parents=True)
    file.write_text('max_value: {{ current_date().year }}\n')
    error = ('Registered adapter: duckdb=1.9.6\nParsing Error\n'
             'Error reading project: report\\report.yml - Runtime Error\nSyntax error near line 51')
    assert trial.classify_parse(2, error, workspace=tmp_path) == 'task_public_metadata_error'
    assert trial.classify_parse(2, error) == 'unclassified_failure'
    assert trial.classify_parse(2, error.replace('Registered adapter: duckdb=1.9.6', ''), workspace=tmp_path) == 'unclassified_failure'
    file.unlink()
    assert trial.classify_parse(2, error, workspace=tmp_path) == 'unclassified_failure'


def test_duplicate_public_sources_are_task_work_not_a_silently_repaired_project(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('duplicate_metadata_preflight', path)
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)
    files = [tmp_path / 'models/schema.yml', tmp_path / 'models/staging/schema.yml']
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('sources:\n  - name: raw\n    tables:\n      - name: data\n')
    original = [file.read_bytes() for file in files]
    error = ('Registered adapter: duckdb=1.9.6\nCompilation Error\n'
             'dbt found two sources with the name "raw_data".\n'
             '  - source.sample.raw.data (models\\schema.yml)\n'
             '  - source.sample.raw.data (models\\staging\\schema.yml)\n')
    assert trial.classify_parse(2, error, workspace=tmp_path) == 'task_public_metadata_error'
    assert [file.read_bytes() for file in files] == original
    files[1].unlink()
    assert trial.classify_parse(2, error, workspace=tmp_path) == 'unclassified_failure'
    generated = tmp_path / 'models/_tableflow_source_bindings/schema.yml'
    generated.parent.mkdir()
    generated.write_bytes(original[1])
    assert trial.classify_parse(2, error.replace('staging', '_tableflow_source_bindings'), workspace=tmp_path) == 'unclassified_failure'


def test_only_existing_unambiguous_raw_relations_get_ephemeral_bindings(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/result.sql').write_text("SELECT * FROM {{ ref('customers') }} JOIN {{ ref('missing_answer') }} USING(customer_id)")
    prep = prepare_module_workspace(workspace)
    assert [row['source_table'] for row in prep['raw_source_bindings']] == ['customers']
    binding = workspace / prep['raw_source_bindings'][0]['path']
    assert "materialized='ephemeral'" in binding.read_text()
    assert 'SELECT * FROM "main"."customers"' in binding.read_text()
    assert not (binding.parent / 'missing_answer.sql').exists()
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as connection:
        assert connection.execute('SELECT count(*) FROM customers').fetchone()[0] == 150
    assert prepare_module_workspace(workspace)['raw_source_bindings'] == []


def test_public_context_is_bounded_and_never_reads_dependency_or_scorer_files(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'TASK.md').write_text('Public instructions' * 100)
    (workspace / 'dbt_packages').mkdir()
    (workspace / 'dbt_packages/private.md').write_text('not public task context')
    (tmp_path / 'gold.sql').write_text('hidden answer')
    context = public_project_context(workspace, {}, max_characters=100)
    assert sum(len(row['content']) for row in context['public_file_previews']) <= 100
    assert context['public_file_inventory'] == ['TASK.md']
    assert context['public_file_previews'][0]['truncated']


def test_shared_remaining_budget_is_reported_to_outer_agent(tmp_path):
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                                   dbt_executable='dbt', source_root=ROOT / 'src')
    generator._public_context = {'public_file_previews': []}
    generator.request_budget_state = {'used': 15, 'limit': 20}
    messages = [{'role': 'system', 'content': 'test'}]
    with patch.object(OurDbtGenerator, '_request_action', return_value=({}, {})):
        generator._request_action(messages, {'write_file'})
    assert 'remaining: 5' in messages[-1]['content']
    assert 'Batched public' in messages[-2]['content']


def test_dbt_tests_and_names_do_not_disable_undocumented_schema_guards():
    assert semantic_documentation({'name': 'output', 'tests': [{'equality': {'model': 'expected'}}]}) == ''
    assert semantic_documentation({'name': 'output', 'columns': [{'name': 'total'}]}) == ''
    assert 'Net amount' in semantic_documentation({'columns': [{'name': 'total', 'description': 'Net amount'}]})


def test_harness_raw_bindings_cannot_be_regenerated_by_the_model(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                                   dbt_executable='dbt', source_root=ROOT / 'src')
    with patch('requests.post', side_effect=AssertionError('No model call')), pytest.raises(ValueError, match='read-only'):
        generator._write(workspace, {'path': 'models/_tableflow_source_bindings/customers.sql', 'content': 'SELECT 1'})


def test_common_generation_transport_policy_preserves_product_payload_and_other_request_limits(tmp_path):
    path = Path(__file__).resolve().parents[1] / 'scripts/run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('spider_generation_policy', path)
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)
    generator = SimpleNamespace(runtime_metadata={})
    response = requests.Response()
    response.status_code = 200
    product = {'model': 'offline', 'max_tokens': 1200}
    with patch.dict(os.environ, {'BIRD_API_BASE': 'https://offline.invalid/v1'}), \
            patch('requests.sessions.Session.request', return_value=response) as transport:
        state = trial.install_budget(4, generator, tmp_path, native_output_limit=8192)
        requests.post('https://offline.invalid/v1/chat/completions', json=product)
        requests.post('https://offline.invalid/v1/chat/completions', json=product)
        requests.post('https://offline.invalid/v1/chat/completions', json={'max_tokens': 4096, 'tools': [{}]})
        requests.post('https://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    calls = transport.call_args_list
    assert [call.kwargs['json'].get('max_tokens') for call in calls] == [8192, 8192, 4096, None]
    assert product['max_tokens'] == 1200 and state['used'] == 4
    assert len((tmp_path / 'transport-overrides.jsonl').read_text().splitlines()) == 2


def test_public_dependency_body_reaches_real_entry_model_messages(tmp_path):
    workspace = tmp_path / 'project'
    make_database(workspace)
    (workspace / 'models').mkdir()
    (workspace / 'models/customer_names.sql').write_text('SELECT name FROM customers -- PUBLIC_DEPENDENCY_SENTINEL')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                                   dbt_executable='dbt', source_root=ROOT / 'src')
    generator._objective = 'List customer names.'
    reply = {'content': '{"sql":"SELECT name FROM customers"}', 'usage': {}}
    with patch.object(OpenAISQLAgent, '_chat', return_value=reply) as model:
        result = generator._write(workspace, {'path': 'models/result.sql', 'content': "SELECT * FROM {{ ref('customer_names') }}"})
    assert result['success']
    assert 'PUBLIC_DEPENDENCY_SENTINEL' in str(model.call_args)
    assert generator.module_calls[0]['dependency_context']['files'][0]['name'] == 'customer_names'
