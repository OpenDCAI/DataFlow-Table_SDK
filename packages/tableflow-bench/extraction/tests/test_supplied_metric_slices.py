import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture
def slices(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    from supplied_metric_slices import metric_slices
    return metric_slices


def example(sql=None):
    sql = sql or ('WITH origin AS (SELECT r.grid AS starting_place,r.team FROM race_records r '
                  'WHERE r.valid = true), grouped AS (SELECT team,COUNT_IF(starting_place=1) AS firsts '
                  'FROM origin GROUP BY team) SELECT * FROM grouped')
    return {'name': 'team_summary', 'path': 'models/team_summary.sql', 'sql': sql,
            'source_sha256': hashlib.sha256(sql.encode()).hexdigest()}


def test_transitive_metric_origin_and_population_are_kept_without_requests(slices):
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')):
        result = slices(example(), ['firsts'])
    assert result['reason'] == 'selected'
    evidence = json.dumps(result)
    assert 'r.grid AS starting_place' in evidence
    assert 'COUNT_IF' in evidence and 'WHERE r.valid = TRUE' in evidence
    assert 'GROUP BY' in evidence
    assert result['model_calls'] == 0


def test_scope_preserves_join_filter_having_and_limit(slices):
    row = example('SELECT a.team,SUM(b.amount) AS total FROM a JOIN b ON a.id=b.id '
                  'WHERE b.amount>0 GROUP BY a.team HAVING COUNT(*)>1 ORDER BY total DESC LIMIT 5')
    result = slices(row, ['total'])
    contexts = json.dumps(result['scopes'])
    for text in ('JOIN b', 'WHERE', 'GROUP BY', 'HAVING', 'ORDER BY', 'LIMIT 5'):
        assert text in contexts


@pytest.mark.parametrize('sql', [
    'SELECT * FROM source', 'SELECT sum(v) AS total FROM {{ mystery() }}',
    'SELECT sum(v) AS total FROM {{ ref("one", "two") }}',
    'SELECT sum(v) AS total FROM {{ source("one") }}',
    'SELECT x AS same,y AS same FROM data',
    'DELETE FROM data; SELECT SUM(x) AS total FROM data',
])
def test_unknown_or_ambiguous_sources_abstain(slices, sql):
    assert not slices(example(sql), ['total'])['fields']


def test_templates_keep_distinct_source_identities(slices):
    result = slices(example('SELECT a.team,SUM(b.v) AS total FROM {{ ref("events") }} a '
                           'JOIN {{ source("billing", "facts") }} b ON a.id=b.id GROUP BY a.team'), ['total'])
    assert result['fields']
    assert 'billing' in json.dumps(result) and 'facts' in json.dumps(result)


def test_budget_omits_whole_slice_never_population_or_expression(slices):
    result = slices(example(), ['team', 'firsts'], maximum_characters=30)
    assert not result['fields'] and not result['scopes']
    assert result['omitted_fields']
    assert all(row['reason'] == 'character_budget' for row in result['omitted_fields'])
    result = slices(example(), ['firsts'], maximum_fields=0)
    assert not result['fields']
    with pytest.raises(ValueError):
        slices(example(), ['firsts'], maximum_characters=1)


def test_stale_digest_and_case_ambiguity_do_not_create_evidence(slices):
    row = example()
    row['source_sha256'] = 'stale'
    assert slices(row, ['firsts'])['reason'] == 'source_digest_mismatch'
    assert not slices(example(), ['firsts', 'FIRSTS'])['fields']


def test_windows_file_digest_and_text_digest_are_distinct_but_verified(slices):
    sql = 'SELECT team,SUM(amount) AS total\nFROM events\nGROUP BY team\n'
    row = example(sql)
    raw = hashlib.sha256(sql.replace('\n', '\r\n').encode()).hexdigest()
    row['source_sha256'] = raw
    result = slices(row, ['total'])
    assert result['fields']
    assert result['source']['source_sha256'] == raw
    assert result['source']['sql_text_sha256'] == hashlib.sha256(sql.encode()).hexdigest()


def test_unknown_physical_wildcard_requires_explicit_public_interface(slices):
    row = example('WITH base AS (SELECT * FROM input_view) '
                  'SELECT COUNT_IF(b.code=1) AS total FROM base b')
    assert not slices(row, ['total'])['fields']
    interface = example('SELECT status_code AS code FROM events')
    interface['name'] = 'input_view'
    result = slices(row, ['total'], input_definitions=[interface])
    assert result['fields']
    assert result['source']['input_interfaces'][0]['source_sha256'] == interface['source_sha256']
    assert 'code' in json.dumps(result['fields'])
    changed = dict(interface, source_sha256='invalid')
    assert not slices(row, ['total'], input_definitions=[changed])['fields']


def test_real_public_metric_slice_needs_no_database_or_answers(slices):
    root = Path(__file__).resolve().parents[4]
    project = root / 'external/spider2-upstream/spider2-dbt/examples/f1001/models'
    if not project.exists():
        pytest.skip('Optional original public input is not installed.')
    from worklist_calculation_context import snapshot_supplied_calculations
    rows, reason = snapshot_supplied_calculations(project.parent)
    assert not reason
    definition = next(row for row in rows if row['name'] == 'finishes_by_constructor')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')):
        result = slices(definition, ['pole_positions'], input_definitions=rows)
    assert result['fields'] and not result['omitted_fields']
    assert 'r.grid AS grid_position_order' in json.dumps(result['fields'])
    assert all(step['expression'] != '*' for step in result['fields'][0]['steps'])
