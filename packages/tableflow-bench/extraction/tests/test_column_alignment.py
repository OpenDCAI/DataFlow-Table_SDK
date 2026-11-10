"""Column hypotheses use aligned public records, never a reference mapping."""

import pandas as pd
import pytest

from tableflow.extraction.core.column_alignment import aligned_column_hypotheses


def example():
    return {
        'observations': pd.DataFrame({'reference': ['ref-Alpha', 'ref-Beta', 'ref-Gamma', 'ref-Delta'],
                                      'col_1': [2, 4, 3, 5], 'k0': ['K0001', 'K0002', 'K0003', 'K0004'],
                                      'col_9': [None] * 4}),
        'readable_copy': pd.DataFrame({'reference': ['ref-Gamma', 'ref-Alpha', 'ref-Delta', 'ref-Beta'],
                                       'quantity': [103, 102, 105, 104], 'Member_ID': [9003, 9001, 9004, 9002],
                                       'empty_label': [None] * 4}),
    }


def test_alignment_uses_record_identity_instead_of_row_position():
    frames = example()
    originals = {name: frame.copy(deep=True) for name, frame in frames.items()}
    rows = aligned_column_hypotheses(frames, 'List the quantity for members.')
    quantity = next(row for row in rows if row['physical_column'] == 'col_1' and row['candidate_label'] == 'quantity')
    assert quantity['aligned_records'] == 4
    assert quantity['comparison'] == 'constant_numeric_difference_on_aligned_records'
    assert any(row['physical_column'] == 'k0' and row['candidate_label'] == 'Member_ID' for row in rows)
    assert not any(row['physical_column'] == 'col_9' for row in rows)
    assert 'conversion' in quantity['scope']
    for name in frames:
        pd.testing.assert_frame_equal(frames[name], originals[name])


def test_duplicate_or_numeric_only_anchor_does_not_establish_record_identity():
    for values in [['same'] * 4, [1, 2, 3, 4], ['K001', 'K002', 'K003', 'K004']]:
        frames = example()
        for frame in frames.values():
            frame['reference'] = values
        assert not aligned_column_hypotheses(frames, 'List quantities.')


def test_nonconstant_value_changes_are_not_reported_as_an_alignment():
    frames = example()
    frames['readable_copy']['quantity'] = [101, 80, 106, 104]
    rows = aligned_column_hypotheses(frames, 'List quantities.')
    assert not any(row['physical_column'] == 'col_1' and row['candidate_label'] == 'quantity' for row in rows)


def test_alignment_is_bounded_and_requires_multiple_shared_records():
    frames = example()
    assert len(aligned_column_hypotheses(frames, 'List quantities.', limit=1)) == 1
    assert aligned_column_hypotheses(frames, 'List quantities.', limit=0) == []
    assert not aligned_column_hypotheses({name: frame.iloc[:2] for name, frame in frames.items()}, 'List quantities.')
    frames['readable_copy']['reference'] = ['no-A', 'no-B', 'no-C', 'no-D']
    assert not aligned_column_hypotheses(frames, 'List quantities.')


def test_large_identifier_alignment_does_not_round_through_floats():
    frames = example()
    large = 2**60
    frames['observations']['k0'] = ['K' + str(large + i) for i in range(4)]
    frames['readable_copy']['Member_ID'] = [large + i for i in [2, 0, 3, 1]]
    rows = aligned_column_hypotheses(frames, 'List member identifiers.')
    assert any(row['physical_column'] == 'k0' and row['candidate_label'] == 'Member_ID' for row in rows)


def test_mixed_textual_record_labels_are_not_rejected_for_containing_some_numbers():
    frames = example()
    frames['observations']['reference'] = ['Section 21', 'Unit.35', 'Section 48', 'Unit.74']
    frames['readable_copy']['reference'] = ['Section 48', 'Section 21', 'Unit.74', 'Unit.35']
    assert any(row['physical_column'] == 'col_1' and row['candidate_label'] == 'quantity'
               for row in aligned_column_hypotheses(frames, 'List quantities.'))


def test_identical_observed_values_with_competing_names_do_not_create_a_unique_label():
    frames = example()
    frames['readable_copy']['unrelated_counter'] = frames['readable_copy']['Member_ID'] + 100
    rows = aligned_column_hypotheses(frames, 'List member quantities.')
    assert not any(row['physical_column'] == 'k0' for row in rows)
    assert any(row['physical_column'] == 'col_1' and row['candidate_label'] == 'quantity' for row in rows)


def test_numeric_anchor_requires_independent_attributes_and_does_not_authorize_value_rewrites():
    order = [3, 0, 4, 1, 2, 5]
    original = pd.DataFrame({'k0': [1, 2, 3, 4, 5, 6], 'field_1': [2, 5, 2, 7, 4, 5],
        'k1': [12, 9, 11, 10, 9, 11], 'field_3': [15, 22, 13, 19, 11, 20]})
    copy = pd.DataFrame({'record_id': [1, 2, 3, 4, 5, 6], 'quantity': original.field_1 + 500,
        'customer_id': original.k1 + 300, 'sequence': original.field_3}).iloc[order].reset_index(drop=True)
    frames = {'records': original, 'readable': copy}
    rows = aligned_column_hypotheses(frames, 'List quantities and customers.')
    row = next(row for row in rows if row['physical_column'] == 'k1')
    assert row['candidate_label'] == 'customer_id' and row['aligned_records'] == 6
    assert row['record_anchor']['basis'].startswith('numeric_equality_corroborated')
    assert 'conversion' in row['scope'] and 'normalization_sql' not in row
    frames['readable'] = copy.drop(columns=['sequence'])
    assert not aligned_column_hypotheses(frames, 'List quantities.')


def test_duplicate_numeric_patterns_cannot_corroborate_their_own_anchor():
    frames = {'a': pd.DataFrame({'k0': range(6), 'field_1': range(6), 'field_2': range(6), 'field_3': range(6)}),
              'b': pd.DataFrame({'id': range(6), 'amount': range(6), 'size': range(6), 'age': range(6)})}
    assert not aligned_column_hypotheses(frames, 'List amounts.')


def test_uniform_text_decoration_can_supply_a_label_without_changing_physical_values():
    frames = {'observed': pd.DataFrame({'k0': [1, 2, 3], 'k1': ['bearing', 'hinge', 'panel']}),
              'decorated': pd.DataFrame({'component_id': [902, 903, 901],
                  'component_name': ['catalog:hinge', 'catalog:panel', 'catalog:bearing']})}
    rows = aligned_column_hypotheses(frames, 'List the component name.')
    name = next(row for row in rows if row['physical_column'] == 'k1')
    assert name['candidate_label'] == 'component_name'
    assert name['comparison'] == 'uniform_text_affix_on_aligned_records'
    assert name['aligned_records'] == 3
    assert 'conversion' in name['scope'] and 'normalization_sql' not in name
    assert frames['observed'].k1.tolist() == ['bearing', 'hinge', 'panel']


@pytest.mark.parametrize('names', [
    ['catalog:hinge', 'different:panel', 'catalog:bearing'],
    ['catalog:hinges', 'catalog:doors', 'catalog:chains'],
])
def test_partial_or_nonuniform_text_similarity_is_not_a_record_mapping(names):
    frames = {'observed': pd.DataFrame({'k0': [1, 2, 3], 'k1': ['bearing', 'hinge', 'panel']}),
              'other': pd.DataFrame({'component_id': [902, 903, 901], 'component_name': names})}
    assert not aligned_column_hypotheses(frames, 'List component names.')


def test_numeric_prefixes_do_not_become_text_anchors_for_offset_fitting():
    frames = {'observed': pd.DataFrame({'k0': ['A001', 'A002', 'A003'], 'k1': [3, 2, 1]}),
              'other': pd.DataFrame({'record_id': ['prefix:A001', 'prefix:A002', 'prefix:A003'],
                                    'quantity': [103, 102, 101]})}
    assert not aligned_column_hypotheses(frames, 'List quantities.')


def test_complete_repeated_categories_can_suggest_a_label_but_not_record_identity():
    frames = {'dirty': pd.DataFrame({'field_1': ['bronze', 'silver', 'bronze', 'gold', 'silver']}),
              'copy': pd.DataFrame({'membership_tier': ['silver', 'gold', 'bronze', 'silver', 'bronze']})}
    counts = {table: len(frame) for table, frame in frames.items()}
    assert not aligned_column_hypotheses(frames, 'List membership tiers.')
    rows = aligned_column_hypotheses(frames, 'List membership tiers.', row_counts=counts)
    assert len(rows) == 1 and rows[0]['candidate_label'] == 'membership_tier'
    assert rows[0]['aligned_records'] == 0 and 'no_record_identity' in rows[0]['record_anchor']['basis']
    assert 'normalization_sql' not in rows[0]
    counts['copy'] = 500
    assert not aligned_column_hypotheses(frames, 'List membership tiers.', row_counts=counts)


def test_category_bags_keep_ambiguity_and_do_not_match_numeric_or_constant_columns():
    frames = {'dirty': pd.DataFrame({'field_1': ['red', 'blue', 'red', 'green', 'blue']}),
              'copy': pd.DataFrame({'color': ['red', 'blue', 'red', 'green', 'blue'],
                                    'zone': ['red', 'blue', 'red', 'green', 'blue']})}
    counts = {table: len(frame) for table, frame in frames.items()}
    assert not aligned_column_hypotheses(frames, 'List color and zone.', row_counts=counts)
    for values in ([1, 2, 1, 3, 2], ['same'] * 5):
        frames = {'dirty': pd.DataFrame({'field_1': values}), 'copy': pd.DataFrame({'color': values})}
        assert not aligned_column_hypotheses(frames, 'List colors.', row_counts=counts)
