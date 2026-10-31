from pathlib import Path
from unittest.mock import patch

import duckdb
import pandas as pd

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from extraction.spider2_dbt.writeback import protect_model_writeback
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

ROOT = Path(__file__).resolve().parents[4]


def test_real_module_write_does_not_replace_a_view_with_a_reference_to_itself(tmp_path):
    workspace = tmp_path / 'project'
    (workspace / 'models').mkdir(parents=True)
    database = workspace / 'sample.duckdb'
    with duckdb.connect(str(database)) as db:
        db.execute('create table raw_data as select * from (values (1, NULL), (1, NULL), (2, 3)) t(id,amount)')
        db.execute('create view report as select *, current_date as evaluated_on from raw_data')
        expected = db.execute('select * from report').fetchdf()
    (workspace / 'models/schema.yml').write_text('models:\n  - name: report\n    columns:\n'
        '      - name: id\n      - name: amount\n      - name: evaluated_on\n')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=ROOT / 'src', artifact_dir=tmp_path / 'artifacts')
    generator._objective = 'Return the report.'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API')), \
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"SELECT id, amount, evaluated_on FROM report"}', 'usage': {}}) as chat:
        result = generator._write(workspace, {'path': 'models/report.sql', 'content': 'SELECT * FROM report'})
    assert result['success'] and chat.call_count == 1
    assert generator.module_calls[-1]['writeback_binding']['status'] == 'rewritten'
    written = (workspace / 'models/report.sql').read_text(encoding='utf-8')
    assert 'CURRENT_DATE' in written and 'FROM "main"."report"' not in written
    with duckdb.connect(str(database)) as db:
        db.execute('create or replace view report as ' + written)
        pd.testing.assert_frame_equal(db.execute('select * from report').fetchdf(), expected)


def test_local_builtin_metadata_allows_duckdb_count_star_but_not_user_macros(tmp_path):
    workspace = tmp_path / 'project'
    workspace.mkdir()
    database = workspace / 'sample.duckdb'
    with duckdb.connect(str(database)) as db:
        db.execute('create table raw_data as select 1 as id')
        db.execute('create view report as select count(*) as n from raw_data')
    result = protect_model_writeback(workspace, workspace / 'models/report.sql', 'select n from main.report', {})
    assert result['status'] == 'rewritten'
    with duckdb.connect(str(database)) as db:
        db.execute('create macro custom_metric(x) as x * 2')
        db.execute('create or replace view report as select custom_metric(id) as n from raw_data')
    result = protect_model_writeback(workspace, workspace / 'models/report.sql', 'select n from main.report', {})
    assert result['status'] == 'unsupported' and 'unverified' in result['reason']
