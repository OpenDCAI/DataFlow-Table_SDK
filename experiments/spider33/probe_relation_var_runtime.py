"""Offline differential against the pinned dbt Var implementation, not a score."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


REFERENCE = r'''
import hashlib,importlib.metadata,inspect,json,sys
from types import SimpleNamespace
from unittest.mock import patch
from dbt.context.base import Var
from dbt.config.project import VarProvider
outputs=[]
with patch('requests.sessions.Session.request',side_effect=AssertionError('Offline only')):
    for case in json.load(sys.stdin):
        values=VarProvider(case['vars']).vars_for(SimpleNamespace(package_name='app'),'duckdb')
        context={'ref':lambda name:chr(34)+name+chr(34)}
        context['var']=Var(context,values)
        rendered=(context['var'](case['name'],case['default']) if 'default' in case else context['var'](case['name']))
        outputs.append(rendered)
files={str(Path):hashlib.sha256(open(Path,'rb').read()).hexdigest() for Path in (inspect.getfile(Var),inspect.getfile(VarProvider))}
print(json.dumps({'version':importlib.metadata.version('dbt-core'),'rendered':outputs,'source_hashes':files}))
'''


def main():
    import yaml
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import _root_variable_values, compile_public_select
    from tableflow.extraction.core.logical_inputs import _query
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a fresh offline receipt path inside the project.')
    cases = [
        {'name': 'selected', 'vars': {'selected': "{{ ref('people') }}"}},
        {'name': 'selected', 'vars': {'selected': "{{ ref('people') }}", 'app': {'selected': "{{ ref('paying') }}"}}},
        {'name': 'selected', 'vars': {'app': {'selected': "{{ var('alias') }}", 'alias': "{{ ref('paying') }}"}}},
        {'name': 'selected', 'vars': {'selected': 'people'}},
        {'name': 'missing', 'vars': {}, 'default': 'people'},
    ]
    environment = {**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false'}
    result = subprocess.run([str(ROOT / '.venv-spider-dbt/Scripts/python.exe'), '-c', REFERENCE],
        input=json.dumps(cases), capture_output=True, text=True, encoding='utf-8', cwd=ROOT, env=environment,
        timeout=30, check=True)
    reference = json.loads(result.stdout)
    if reference['version'] != '1.9.8':
        raise SystemExit('This receipt must not silently change its reference DBT version.')
    rows = []
    for index, case in enumerate(cases):
        with tempfile.TemporaryDirectory(prefix='tableflow-var-oracle-') as directory:
            workspace = Path(directory)
            (workspace / 'models').mkdir()
            (workspace / 'dbt_project.yml').write_text(yaml.safe_dump({'name': 'app', 'vars': case['vars']}), encoding='utf-8')
            expression = "var('" + case['name'] + "'" + (",'" + case['default'] + "'" if 'default' in case else '') + ')'
            proposal = 'SELECT * FROM {{ ' + expression + ' }}'
            bindings = {'people': ('main', 'people'), 'paying': ('main', 'paying')}
            context = logical_dependency_context(workspace, proposal, bindings, cli_vars={})
            translated = compile_public_select(proposal, bindings, [], relation_variables=_root_variable_values(context))
            _, actual = _query(translated)
            _, expected = _query('SELECT * FROM ' + reference['rendered'][index])
            rows.append({'case': index, 'actual_relations': sorted(actual), 'expected_relations': sorted(expected),
                         'equivalent_relation_selection': actual == expected})
    report = {'model_calls': 0, 'model_api_cost_usd': 0, 'official_accuracy_measured': False,
        'scope': 'Toy root-project relation vars only, using pinned VarProvider/Var with stub relation functions. '
                 'Not full DBT compilation, package resolution, CLI overrides or benchmark success.',
        'dbt_reference_version': reference['version'], 'reference_source_hashes': reference['source_hashes'],
        'checks': rows, 'all_checks_pass': all(row['equivalent_relation_selection'] for row in rows)}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'checks': len(rows), 'all_checks_pass': report['all_checks_pass']}))
    if not report['all_checks_pass']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
