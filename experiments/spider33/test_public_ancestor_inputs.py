import hashlib

from prepare_public_ancestor_inputs import ancestor_frontier


def test_only_unchanged_documented_ancestors_are_eligible_and_generated_descendants_are_excluded(tmp_path):
    sources = {'models/target.sql': 'select * from upstream',
               'models/upstream.sql': 'select id from raw',
               'models/tmp.sql': 'select * from raw',
               'models/other_generated.sql': 'select 42 as id',
               'models/tainted.sql': 'select * from other_generated'}
    hashes = {}
    for relative, text in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    def node(name, parents=(), columns=True):
        return {'name': name, 'original_file_path': 'models/' + name + '.sql', 'schema': 'main',
                'package_name': 'pkg', 'resource_type': 'model', 'depends_on': {'nodes': list(parents)},
                'columns': {'id': {'name': 'id'}} if columns else {}}
    nodes = {'target': node('target', ['upstream', 'tmp', 'tainted']),
             'upstream': node('upstream'), 'tmp': node('tmp', columns=False),
             'tainted': node('tainted', ['other_generated']), 'other_generated': node('other_generated')}
    selected, skipped = ancestor_frontier(nodes, ['target', 'other_generated'],
        written_paths={'models/target.sql', 'models/other_generated.sql'}, public_hashes=hashes,
        workspace=tmp_path, project_name='pkg')
    assert [item['name'] for item in selected] == ['upstream']
    assert {row['reason'] for row in skipped} == {'no_declared_column_metadata', 'depends_on_agent_generated_values'}
    (tmp_path / 'models/upstream.sql').write_text('select 999 as id')
    selected, skipped = ancestor_frontier(nodes, ['target', 'other_generated'],
        written_paths={'models/target.sql', 'models/other_generated.sql'}, public_hashes=hashes,
        workspace=tmp_path, project_name='pkg')
    assert not selected
    assert any(row['reason'] == 'not_unchanged_public_input' for row in skipped)
