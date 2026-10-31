import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest


ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location('bird_sql_value_context', ROOT / 'experiments/bird_sql/value_context.py')
context = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(context)


def test_preserves_physical_spelling_and_lineage():
    data = {'district': pd.DataFrame({'A3': ['Prague', 'central Bohemia', 'east Bohemia']})}
    packet = context.build_value_context('Accounts in East Bohemia region', data)
    assert packet['values'] == [{'table': 'district', 'column': 'A3', 'observed_value': 'east Bohemia'}]
    assert data['district'].A3.iloc[2] == 'east Bohemia'


def test_ambiguous_case_variants_are_not_silently_selected():
    data = {'codes': pd.DataFrame({'code': ['ABC', 'abc']})}
    assert len(context.build_value_context('Find ABC', data)['values']) == 2


def test_word_boundaries_and_no_semantic_guess():
    data = {'t': pd.DataFrame({'location': ['York', 'New York', 'France']})}
    assert context.build_value_context('Count New Yorkers', data)['values'] == []
    assert context.build_value_context('Find French accounts', data)['values'] == []


def test_bounded_samples_are_not_advertised_as_full_scan():
    data = {'t': pd.DataFrame({'location': ['other'] * 128 + ['East Bohemia']})}
    result = context.build_value_context('East Bohemia', data)
    assert result['values'] == [] and result['rows_per_table_limit'] == 128


def test_exact_serialized_budget():
    data = {'t': pd.DataFrame({'location': ['East Bohemia'], 'description': ['East Bohemia']})}
    result = context.build_value_context('East Bohemia', data, maximum_characters=300)
    assert len(json.dumps(result, ensure_ascii=False)) <= 300
    assert len(result['values']) == 1


def test_empty_context_preserves_original_packet_identity():
    packet = {'tables': []}
    assert context.augment_packet(packet, 'Unknown', {}) is packet


def test_nulls_types_and_column_caps():
    data = {'t': pd.DataFrame({'one': [None, 8, 'alpha'], 'two': ['beta', 'beta', 'beta']})}
    result = context.build_value_context('alpha beta', data, maximum_columns=1)
    assert result['columns_examined'] == 1
    assert result['values'][0]['observed_value'] == 'alpha'


@pytest.mark.parametrize('setting', [dict(maximum_characters=0), dict(maximum_values=-1), dict(rows_per_table=-1)])
def test_invalid_budgets_are_rejected(setting):
    with pytest.raises(ValueError):
        context.build_value_context('hello', {}, **setting)


def test_real_entry_receives_bounded_values_without_extra_model_calls(tmp_path, monkeypatch):
    from tableflow.extraction import ExtractionEntry
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    import requests
    import httpx

    source = tmp_path / 'places.csv'
    pd.DataFrame({'region': ['Prague', 'central Bohemia', 'east Bohemia']}).to_csv(source, index=False)
    original = OpenAISQLAgent._schema_context
    captured = []

    def packet(self, ctx):
        return context.augment_packet(original(self, ctx), ctx.question, ctx.profile_samples)

    def chat(self, messages, **kwargs):
        captured.append(messages)
        return {'content': json.dumps({'sql': "SELECT COUNT(*) AS count FROM places WHERE region='east Bohemia'"}),
                'usage': {'prompt_tokens': 0, 'completion_tokens': 0}}

    def no_network(*args, **kwargs):
        raise AssertionError('Offline test must not contact any provider')

    monkeypatch.setattr(OpenAISQLAgent, '_schema_context', packet)
    monkeypatch.setattr(OpenAISQLAgent, '_chat', chat)
    monkeypatch.setattr(requests.sessions.Session, 'request', no_network)
    monkeypatch.setattr(httpx.Client, 'send', no_network)
    monkeypatch.setattr(httpx.AsyncClient, 'send', no_network)
    result = ExtractionEntry(model_name='offline', fast_model_name='offline',
        fast_api_base='http://offline.invalid/v1', fast_api_key='offline', settings_path=None,
        base_savedir=str(tmp_path / 'artifacts'), pipeline_mode='hybrid', fast_context_mode='format_adaptive').extract(
            question='How many places in East Bohemia?', datasource_specs=[{
                'id': 1, 'name': 'places', 'type': 'csv', 'connection_config': {'file_path': str(source)}}])
    assert result['success']
    assert len(captured) == 1
    assert 'query_relevant_value_observations' in captured[0][1]['content']
    assert 'east Bohemia' in captured[0][1]['content']
