from unittest.mock import patch

import duckdb
import pandas as pd
import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext, _column_profile, _nullable_boolean_observation


@pytest.mark.parametrize('series', [pd.Series([True, None, False, None], dtype=object),
                                  pd.Series([True, None, False, None], dtype='boolean')])
def test_nullable_boolean_domain_counts_do_not_normalize_missing_values(series):
    before = series.copy(deep=True)
    assert _nullable_boolean_observation(series, sample_values=2) == {
        'observed_rows': 4, 'true': 1, 'false': 1, 'null': 2, 'scope': 'observed_loaded_rows_only'}
    pd.testing.assert_series_equal(series, before)


@pytest.mark.parametrize('series', [pd.Series([1, 0, None]), pd.Series(['true', 'false', None]),
                                  pd.Series([True, 1, None], dtype=object), pd.Series([None, None], dtype=object),
                                  pd.Series([True, False])])
def test_nonboolean_or_nonnullable_fields_are_not_given_boolean_semantics(series):
    assert _nullable_boolean_observation(series, sample_values=2) is None


def test_disabled_value_sampling_does_not_add_boolean_domain_evidence():
    frame = pd.DataFrame({'flag': pd.Series([True, None], dtype='boolean')})
    assert _nullable_boolean_observation(frame.flag, sample_values=0) is None
    assert 'observed_boolean_domain' not in _column_profile(frame, sample_values=0)[0]


def test_physical_nullable_boolean_with_no_known_values_is_not_assumed_false():
    observation = _nullable_boolean_observation(pd.Series([None, None], dtype='boolean'), sample_values=2)
    assert observation['true'] == observation['false'] == 0 and observation['null'] == 2


def test_real_schema_contains_evidence_but_sql_null_policy_is_unchanged(tmp_path):
    file = tmp_path / 'events.parquet'
    with duckdb.connect() as db:
        db.execute('COPY (SELECT TRUE AS flag UNION ALL SELECT NULL UNION ALL SELECT NULL) TO ? (FORMAT PARQUET)', [str(file)])
    specs = [{'name': 'events', 'type': 'parquet', 'connection_config': {'table_name': 'events', 'file_path': str(file)}}]
    context = CoreToolContext(question='Exclude explicitly flagged events.', datasource_specs=specs)
    agent = OpenAISQLAgent(ExtractionConfig())
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')):
        schema = agent._schema_context(context)
        column = schema['tables'][0]['columns'][0]
        assert column['observed_boolean_domain']['false'] == 0
        assert column['observed_boolean_domain']['null'] == 2
        assert any('NULL is not FALSE' in text for text in schema['instructions'])
        context.execute_sql('SELECT flag FROM events WHERE flag=FALSE')
        assert context.last_success['row_count'] == 0
        context.execute_sql('SELECT flag FROM events WHERE flag IS NOT TRUE')
        assert context.last_success['row_count'] == 2
