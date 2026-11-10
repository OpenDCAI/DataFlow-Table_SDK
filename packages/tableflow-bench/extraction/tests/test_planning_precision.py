"""Planning regressions on synthetic inputs, without reference answers or API calls."""

from itertools import permutations

import pandas as pd
import pytest

from tableflow.extraction.core.planning import analyze_question
from tableflow.extraction.core.native_engine import _common_join_key, _named_join_keys
from tableflow.extraction.core.sampling import representative_values
from tableflow.extraction.core.measured_context import column_measurements, observed_integer_sequence


def plan(question):
    return analyze_question({
        'question': question,
        'datasource_specs': [{'name': 'customers'}, {'name': 'unrelated_log'}],
        'schema_context': {'schema_text': '- "id" (int)\n- "country" (str)'},
    })


@pytest.mark.parametrize('question', [
    'List country names.', 'Show customer summaries.', 'List administrators.',
    'Show the order identifiers.', 'List items with status "count".',
])
def test_substrings_and_literals_do_not_imply_aggregation(question):
    assert not plan(question)['requires_aggregation']


@pytest.mark.parametrize('question', [
    'Count the customers.', 'What is the minimum price?', 'Find the maximum cost.',
    'Give average revenue.', 'Sum the amounts.', '统计每个客户的平均消费。',
])
def test_explicit_aggregates_remain_detected(question):
    assert plan(question)['requires_aggregation']


def test_multiple_available_sources_do_not_require_a_join():
    assert plan('List customer names.')['requires_join'] is None
    assert plan('Join customers to their orders.')['requires_join']
    assert plan('关联客户与订单。')['requires_join']


def test_identifier_word_not_a_substring_match():
    assert plan('List country names.')['mentioned_columns'] == ['country']
    assert plan('List identifiers.')['mentioned_columns'] == []


def test_existing_order_limit_and_distinct_rules():
    result = plan('List the top 3 unique names sorted descending.')
    assert result['requires_ordering']
    assert result['order_direction'] == 'desc'
    assert result['requested_limit'] == 3
    assert result['requires_distinct']
    assert not plan('List the order identifiers.')['requires_ordering']


def test_ambiguous_common_columns_are_stable_candidates_not_an_automatic_join():
    expected = [('id', 'id'), ('name', 'name'), ('status', 'status')]
    for columns in permutations(['status', 'id', 'name']):
        assert _named_join_keys('left', columns, 'right', columns) == expected
        assert _common_join_key('left', columns, 'right', columns) is None


def test_explicit_foreign_key_takes_precedence_over_shared_attributes():
    left = ['id', 'status', 'name']
    right = ['id', 'status', 'customer_id']
    assert _named_join_keys('customers', left, 'orders', right) == [('id', 'customer_id')]
    assert _common_join_key('customers', left, 'orders', right) == ('id', 'customer_id')
    assert _common_join_key('orders', right, 'customers', left) == ('customer_id', 'id')


def test_unrelated_identifier_suffix_is_not_a_foreign_key():
    assert _named_join_keys('customers', ['id'], 'payments', ['invoice_id']) == []
    assert _common_join_key('customers', ['id'], 'payments', ['invoice_id']) is None


def test_single_named_common_key_still_works():
    assert _common_join_key('left', ['account_key', 'name'], 'right',
                            ['account_key', 'amount']) == ('account_key', 'account_key')


def test_bounded_samples_replace_repetition_not_add_more_values():
    assert representative_values(pd.Series(['A', 'A', None, 'B', 'C']), 2) == ['A', 'B']
    assert representative_values(pd.Series([None, 4, 4, 9]), 2) == ['4.0', '9.0']
    assert representative_values(pd.Series(['A', 'B']), 0) == []
    assert representative_values(pd.Series(['A'] * 128 + ['B']), 2) == ['A']
    assert representative_values(pd.Series([None] * 128 + ['B']), 2) == []


def test_sampling_preserves_order_and_physical_formats():
    assert representative_values(pd.Series(['0001', '0001', 'C002', '003']), 2) == ['0001', 'C002']


def test_schema_uses_same_diverse_samples(tmp_path):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    path = tmp_path / 'items.csv'
    path.write_text('label,amount\nA,2\nA,2\nB,5\n', encoding='utf-8')
    ctx = CoreToolContext(question='List labels.', datasource_specs=[{
        'name': 'items', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'items'},
    }], sample_values=2)
    profiles = ctx.schema_payload()['tables'][0]['columns']
    assert profiles[0]['sample_values'] == ['A', 'B']
    assert profiles[1]['sample_values'] == ['2', '5']


def test_measurements_are_observed_not_semantic_labels():
    result = column_measurements(pd.DataFrame({'anonymous': [1, 1, 9, None],
                                              'category': ['red', 'blue', 'red', None]}))
    assert result['complete'] and result['sample_rows'] == 4
    assert result['columns'][0] == {'column': 'anonymous', 'non_null': 3,
                                    'distinct': 2, 'numeric_range': ['1.0', '9.0']}
    assert 'numeric_range' not in result['columns'][1]


def test_measured_profile_handles_empty_partial_nonfinite_and_large_keys():
    assert column_measurements(pd.DataFrame({'a': [None, None]}))['columns'][0]['non_null'] == 0
    assert not column_measurements(pd.DataFrame({'a': range(200)}))['complete']
    assert 'numeric_range' not in column_measurements(pd.DataFrame({'a': [float('inf')]}))['columns'][0]
    assert column_measurements(pd.DataFrame({'a': [2**60, 2**60 + 1]}))['columns'][0]['numeric_range'] == [
        str(2**60), str(2**60 + 1)]


def test_public_context_mode_is_explicit_and_validated(tmp_path):
    from tableflow.extraction import ExtractionEntry
    entry = ExtractionEntry(base_savedir=str(tmp_path), fast_context_mode='measured')
    assert entry.config.fast_context_mode == 'measured'
    with pytest.raises(ValueError, match='fast_context_mode'):
        ExtractionEntry(base_savedir=str(tmp_path), fast_context_mode='unknown')


def test_sequence_evidence_reports_observations_without_assigning_business_meaning():
    assert observed_integer_sequence(pd.Series([1, 2, 3])) == {'step': 1, 'observed_values': 3}
    assert observed_integer_sequence(pd.Series([3, 2, 1])) == {'step': -1, 'observed_values': 3}
    assert observed_integer_sequence(pd.Series([5, 10, 5])) is None
    assert observed_integer_sequence(pd.Series(['A1', 'A2', 'A3'])) is None
    assert observed_integer_sequence(pd.Series([2**60, 2**60 + 1, 2**60 + 2])) == {'step': 1, 'observed_values': 3}
    assert observed_integer_sequence(pd.Series(range(200)))['observed_values'] == 128
