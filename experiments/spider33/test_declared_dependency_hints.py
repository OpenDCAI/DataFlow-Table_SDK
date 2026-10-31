import pytest

from declared_dependency_hints import declared_dependency_hints, declared_references


def make_project(root, refs):
    import yaml
    models = root / 'models'
    models.mkdir()
    (models / 'schema.yml').write_text(yaml.safe_dump({'models': [{'name': 'output', 'refs': refs}]}))
    (models / 'upstream.sql').write_text('select 1 as id')
    return 'models/schema.yml'


def test_only_explicit_existing_dependency_not_name_similarity(tmp_path):
    schema = make_project(tmp_path, [{'name': 'upstream'}])
    (tmp_path / 'models/unrelated.sql').write_text('select 2')
    report = declared_dependency_hints(tmp_path, schema, 'output')
    assert report['dependency_refs'] == ['upstream']
    assert report['model_calls'] == 0
    assert not report['used_for_live_generation']


def test_ambiguous_definition_is_not_arbitrarily_selected(tmp_path):
    schema = make_project(tmp_path, ['upstream'])
    nested = tmp_path / 'dbt_packages/plugin/models'
    nested.mkdir(parents=True)
    (nested / 'upstream.sql').write_text('select 2')
    report = declared_dependency_hints(tmp_path, schema, 'output')
    assert not report['dependency_refs']
    assert report['unavailable'][0]['reason'] == 'missing_or_ambiguous_public_definition'


@pytest.mark.parametrize('refs', [['output'], ['upstream', 'upstream'], ['../private'], ['upstream; drop table x']])
def test_malformed_or_self_referential_hints_are_rejected(tmp_path, refs):
    schema = make_project(tmp_path, refs)
    with pytest.raises(ValueError):
        declared_dependency_hints(tmp_path, schema, 'output')


def test_evaluation_directory_cannot_supply_definition(tmp_path):
    schema = make_project(tmp_path, ['missing'])
    hidden = tmp_path / 'gold/models'
    hidden.mkdir(parents=True)
    (hidden / 'missing.sql').write_text('select 42')
    report = declared_dependency_hints(tmp_path, schema, 'output')
    assert not report['dependency_refs']


def test_singular_ref_metadata_has_identical_explicit_dependency_semantics(tmp_path):
    import yaml
    schema = make_project(tmp_path, [{'name': 'upstream'}])
    expected = declared_dependency_hints(tmp_path, schema, 'output')['dependency_refs']
    path = tmp_path / schema
    path.write_text(yaml.safe_dump({'models': [{'name': 'output', 'ref': [{'name': 'upstream'}]}]}))
    report = declared_dependency_hints(tmp_path, schema, 'output')
    assert report['dependency_refs'] == expected == ['upstream']
    assert report['declaration_fields'] == ['ref'] and report['model_calls'] == 0


def test_equivalent_dual_spellings_do_not_duplicate_dependency_context():
    names, fields = declared_references({'refs': ['a', 'b'], 'ref': [{'name': 'b'}, {'name': 'a'}]})
    assert names == ['a', 'b'] and fields == ['refs', 'ref']


@pytest.mark.parametrize('model', [
    {'ref': {'name': 'a'}}, {'ref': 'a'}, {'ref': None}, {'ref': ['a', 'A']},
    {'refs': ['a'], 'ref': ['b']}, {'refs': [], 'ref': ['b']}, {'ref': ['../hidden']},
])
def test_ambiguous_or_unbounded_singular_declarations_fail_closed(model):
    with pytest.raises(ValueError):
        declared_references(model)


@pytest.mark.parametrize('limit', [True, 0, 13, 1.0])
def test_invalid_name_budget_is_rejected_even_when_metadata_is_empty(limit):
    with pytest.raises(ValueError):
        declared_references({}, max_names=limit)
