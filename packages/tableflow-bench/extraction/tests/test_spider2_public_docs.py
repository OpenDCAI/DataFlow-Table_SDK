"""Public metadata retrieval is bounded, literal and independent of gold."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from extraction.spider2_dbt.public_docs import public_documentation_blocks
from extraction.spider2_dbt.module_adapter import semantic_documentation


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def test_only_referenced_blocks_and_their_dependencies_are_retrieved(tmp_path):
    (tmp_path / 'docs.md').write_text(
        "{% docs amount %}Use cents. {{ doc('currency') }}{% enddocs %}\n"
        "{% docs currency %}All values are USD.{% enddocs %}\n"
        "{% docs unrelated %}Unrelated private prose.{% enddocs %}")
    packet = public_documentation_blocks(tmp_path, "{{ doc('amount') }}")
    assert [row['name'] for row in packet['blocks']] == ['amount', 'currency']
    assert 'Unrelated private' not in json.dumps(packet)
    assert not packet['truncated']
    assert all(len(row['sha256']) == 64 for row in packet['blocks'])


def test_no_document_refs_means_no_file_reads(tmp_path):
    with patch.object(Path, 'rglob', side_effect=AssertionError('Unnecessary scan')):
        assert public_documentation_blocks(tmp_path, 'Plain column description.') == {}


def test_duplicate_names_are_not_silently_chosen(tmp_path):
    (tmp_path / 'first.md').write_text('{% docs amount %}Gross amount.{% enddocs %}')
    package = tmp_path / 'dbt_packages/pkg/models'
    package.mkdir(parents=True)
    (package / 'docs.md').write_text('{% docs amount %}Net amount.{% enddocs %}')
    packet = public_documentation_blocks(tmp_path, "{{ doc('amount') }}")
    assert len(packet['blocks']) == 2
    assert all(row['ambiguous_name'] for row in packet['blocks'])
    assert {row['namespace'] for row in packet['blocks']} == {None, 'pkg'}


def test_budget_cycles_and_missing_names_are_explicit(tmp_path):
    (tmp_path / 'docs.md').write_text("{% docs a %}{{ doc('b') }} repeated public text{% enddocs %}"
                                     "{% docs b %}{{ doc('a') }}{% enddocs %}")
    packet = public_documentation_blocks(tmp_path, "{{ doc('a') }} {{ doc('missing') }}", max_characters=18)
    assert sum(len(row['text']) for row in packet['blocks']) <= 18
    assert packet['truncated']
    assert packet['unavailable_names'] == ['missing']


def test_hidden_or_parent_docs_are_not_sources(tmp_path):
    workspace = tmp_path / 'project'
    workspace.mkdir()
    (tmp_path / 'private.md').write_text('{% docs answer %}Private parent answer.{% enddocs %}')
    (workspace / 'gold').mkdir()
    (workspace / 'gold/docs.md').write_text('{% docs answer %}Private gold answer.{% enddocs %}')
    packet = public_documentation_blocks(workspace, "{{ doc('answer') }}")
    assert packet['unavailable_names'] == ['answer']
    assert not packet['blocks']


def test_jinja_is_not_executed_and_namespace_is_not_guessed(tmp_path):
    (tmp_path / 'docs.md').write_text("{% docs plain %}{{ env_var('SECRET') }}{% enddocs %}")
    packet = public_documentation_blocks(tmp_path, "{{ doc('plain') }}")
    assert "env_var('SECRET')" in packet['blocks'][0]['text']
    assert public_documentation_blocks(tmp_path, "{{ doc('pkg', 'plain') }}") == {}


def test_actual_serialized_model_contract_preserves_both_quote_styles(tmp_path):
    (tmp_path / 'docs.md').write_text(
        '{% docs single %}Single quoted.{% enddocs %}'
        '{% docs double %}Double quoted.{% enddocs %}'
        '{% docs nested %}Nested dependency.{% enddocs %}')
    contract = {'columns': [
        {'name': 'a', 'description': "{{ doc('single') }}"},
        {'name': 'b', 'description': '{{ doc("double") }}'},
        {'name': 'c', 'description': '{{ doc("nested") }}'},
    ]}
    documentation = semantic_documentation(contract)
    assert '\\"double\\"' in documentation
    packet = public_documentation_blocks(tmp_path, documentation)
    assert [row['name'] for row in packet['blocks']] == ['single', 'double', 'nested']
    assert not packet['unavailable_names']


def test_json_values_are_decoded_once_without_inventing_references(tmp_path):
    (tmp_path / 'docs.md').write_text('{% docs literal %}Public text.{% enddocs %}')
    document = json.dumps({'{{ doc("not_a_value") }}': 'ordinary text',
                           'nested': [{'text': '{{ doc("literal") }}'}],
                           'escaped_literal': r'{{ doc(\"not_a_ref\") }}'})
    packet = public_documentation_blocks(tmp_path, document)
    assert [row['name'] for row in packet['blocks']] == ['literal']
    assert not packet['unavailable_names']
