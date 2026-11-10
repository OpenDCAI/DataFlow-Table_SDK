import json
from pathlib import Path

import pytest


@pytest.fixture
def classify(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import audit_metric_index_applicability as module
    return module.classify_packet


def test_absent_reference_is_exactly_unaffected_without_retrieval(classify):
    assert classify({'semantic_context': '{"public_model_contract": {"description":"plain"}}'}, []) == {
        'changed': False, 'reason': 'no_selected_reference'}


def test_changed_reference_keeps_complete_sql_and_budget(classify):
    definition = {'name': 'summary', 'sql': 'SELECT category,SUM(amount) AS total,COUNT(*) AS events '
                  'FROM invoices WHERE amount>0 GROUP BY category'}
    context = {'related_calculation_definitions': {'documents': [definition]}}
    packet = {'semantic_context': json.dumps(context), 'required_columns': ['total', 'events']}
    before = dict(packet)
    result = classify(packet, [])
    assert result['changed'] and result['full_reference_sql_retained']
    assert result['reference_characters_after'] <= 6000
    assert packet == before
