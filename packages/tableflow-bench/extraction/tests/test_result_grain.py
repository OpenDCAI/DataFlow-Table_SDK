"""A declared tie policy constrains existing answers without an LLM or gold data."""

from unittest.mock import patch

import pandas as pd
import pytest
import sqlglot

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.result_grain import singular_identity_candidate


SQL = 'SELECT v.label AS label FROM venues v WHERE v.price=(SELECT MIN(price) FROM venues)'


def setup_frames():
    frames = {'venues': pd.DataFrame({'venue_id': [7, 3, 9], 'label': ['A', 'B', 'C'], 'price': [2, 2, 5]})}
    schema = {'tables': [{'name': name, 'rows': len(frame),
                         'columns': [{'name': str(column)} for column in frame.columns]}
                        for name, frame in frames.items()]}
    return schema, frames


def test_existing_filter_is_preserved_and_identity_breaks_ties_not_row_order():
    schema, frames = setup_frames()
    candidate = singular_identity_candidate('Find the cheapest venue.', SQL, schema, frames)
    assert candidate['identity_column'] == 'venue_id'
    before, after = sqlglot.parse_one(SQL), sqlglot.parse_one(candidate['sql'])
    assert before.args['where'] == after.args['where']
    assert after.args['limit'].expression.this == '1'
    assert 'venue_id' in after.args['order'].sql()


def test_ranked_subquery_selects_an_input_but_does_not_cap_final_rows():
    schema, frames = setup_frames()
    sql = 'SELECT label FROM venues WHERE price=(SELECT price FROM venues ORDER BY price LIMIT 1)'
    assert singular_identity_candidate('Find the cheapest venue.', sql, schema, frames)


@pytest.mark.parametrize('question', ['List all cheapest venues.', 'List the cheapest venues.',
    'Find the cheapest venue per city.', 'Find the cheapest venue including ties.', 'List venue labels.'])
def test_plural_and_unspecified_requests_are_not_capped(question):
    schema, frames = setup_frames()
    assert not singular_identity_candidate(question, SQL, schema, frames)


@pytest.mark.parametrize('mode', ['incomplete', 'duplicate_key', 'no_named_identity', 'documentation', 'ambiguous_keys'])
def test_weak_identity_evidence_does_not_authorize_tie_selection(mode):
    schema, frames = setup_frames()
    if mode == 'incomplete':
        schema['tables'][0]['rows'] = 500
    elif mode == 'duplicate_key':
        frames['venues']['venue_id'] = [1, 1, 3]
    elif mode == 'no_named_identity':
        frames['venues'] = frames['venues'].rename(columns={'venue_id': 'k0'})
    elif mode == 'documentation':
        schema['semantic_context'] = 'Return ties when prices coincide.'
    else:
        frames['venues']['venue_key'] = [8, 4, 1]
    assert not singular_identity_candidate('Find the cheapest venue.', SQL, schema, frames)


def test_unranked_aggregated_and_already_limited_results_are_unchanged():
    schema, frames = setup_frames()
    for sql in ['SELECT label FROM venues', SQL + ' LIMIT 1',
                'SELECT SUM(price) FROM venues', 'SELECT DISTINCT label FROM venues ORDER BY price',
                'WITH v AS (SELECT * FROM venues) SELECT label FROM v ORDER BY price']:
        assert not singular_identity_candidate('Find the cheapest venue.', sql, schema, frames)


def test_local_execution_preserves_usage_and_selects_lowest_identity(tmp_path):
    _, frames = setup_frames()
    path = tmp_path / 'venues.csv'
    frames['venues'].to_csv(path, index=False)
    initial = {'success': True, 'last_sql': SQL, 'query_result_data': {
        'data': [{'label': 'A'}, {'label': 'B'}], 'columns': ['label'], 'row_count': 2},
        'llm_input_tokens': 10, 'llm_output_tokens': 4, 'sdk_num_turns': 1, 'cost': .002}
    agent = OpenAISQLAgent(ExtractionConfig(fast_singular_grain=True))
    with patch.object(agent, '_chat', side_effect=AssertionError('No additional model request')):
        updated = agent.finalize_singular_grain(initial, question='Find the cheapest venue.',
            datasource_specs=[{'name': 'venues', 'type': 'csv', 'connection_config': {'file_path': str(path)}}],
            required_columns=['label'])
    assert updated['query_result_data']['data'] == [{'label': 'B'}]
    assert updated['llm_input_tokens'] == 10 and updated['sdk_num_turns'] == 1 and updated['cost'] == .002
    assert updated['semantic_review_history'][0]['model_calls'] == 0
    assert initial['query_result_data']['row_count'] == 2


def joined_setup():
    frames = {
        'data_abc': pd.DataFrame({'k0': [7, 3, 9], 'label': ['A', 'B', 'C']}),
        'sales': pd.DataFrame({'owner': [7, 3, 7, 9], 'price': [2, 2, 2, 5]}),
    }
    schema = {'tables': [{'name': name, 'rows': len(frame),
                         'columns': [{'name': str(column)} for column in frame.columns]}
                        for name, frame in frames.items()]}
    sql = ('SELECT x.label FROM data_abc x JOIN sales s ON x.k0=s.owner '
           'WHERE s.price=(SELECT MIN(price) FROM sales)')
    return schema, frames, sql


@pytest.mark.parametrize('reverse', [False, True])
def test_anonymous_parent_key_is_verified_from_existing_complete_relationship(reverse):
    schema, frames, sql = joined_setup()
    if reverse:
        sql = sql.replace('x.k0=s.owner', 's.owner=x.k0')
    result = singular_identity_candidate('Find the owner who made the cheapest sale.', sql, schema, frames)
    assert result['identity_column'] == 'k0'
    assert result['identity_basis'] == 'existing_join_complete_unique_parent_key'
    before, after = sqlglot.parse_one(sql), sqlglot.parse_one(result['sql'])
    assert before.args['where'] == after.args['where']
    assert before.args['joins'] == after.args['joins']


@pytest.mark.parametrize('mode', ['incomplete_child', 'duplicate_parent', 'null_parent', 'unmatched_child',
    'outer_join', 'or_join', 'arithmetic', 'ambiguous_key', 'self_join', 'lossy_comparison'])
def test_anonymous_identity_requires_complete_unambiguous_lossless_relationship(mode):
    schema, frames, sql = joined_setup()
    if mode == 'incomplete_child':
        schema['tables'][1]['rows'] = 1000
    elif mode == 'duplicate_parent':
        frames['data_abc']['k0'] = [7, 7, 9]
    elif mode == 'null_parent':
        frames['data_abc']['k0'] = [7, None, 9]
    elif mode == 'unmatched_child':
        frames['sales']['owner'] = [7, 3, 8, 9]
    elif mode == 'outer_join':
        sql = sql.replace('JOIN sales', 'LEFT JOIN sales')
    elif mode == 'or_join':
        sql = sql.replace('x.k0=s.owner', 'x.k0=s.owner OR s.price=2')
    elif mode == 'arithmetic':
        sql = sql.replace('x.k0=s.owner', 'x.k0+1=s.owner')
    elif mode == 'ambiguous_key':
        frames['data_abc']['k1'] = [11, 12, 13]
        frames['sales']['other_owner'] = [11, 12, 11, 13]
        sql = sql.replace('x.k0=s.owner', 'x.k0=s.owner AND x.k1=s.other_owner')
    elif mode == 'self_join':
        sql = sql.replace('WHERE s.price', 'JOIN data_abc y ON y.k0=x.k0 WHERE s.price')
    else:
        sql = sql.replace('x.k0=s.owner', 'CAST(x.k0 AS TINYINT)=CAST(s.owner AS TINYINT)')
    assert not singular_identity_candidate('Find the owner who made the cheapest sale.', sql, schema, frames)
