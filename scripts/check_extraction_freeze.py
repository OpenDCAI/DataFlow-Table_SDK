"""Offline wheel/install/import acceptance in a fresh directory, no model calls.

Build tools must already be installed. Use --build-python for a separate build
interpreter; the running interpreter supplies the already validated dependencies.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

from freeze_extraction import verify


def run(archive, output, build_python):
    proof = verify(archive)
    output.mkdir(parents=True, exist_ok=False)
    source = output / 'source'
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(source)  # verify() has rejected traversal and duplicates.
    site = output / 'installed'
    wheels = output / 'wheels'
    steps = []
    env = {k: v for k, v in os.environ.items() if not any(part in k.upper()
           for part in ('KEY', 'TOKEN', 'SECRET', 'PYTHONPATH', 'BIRD', 'SPIDER',
                        'ANTHROPIC', 'OPENAI', 'TABLEFLOW', 'DF_API', 'EVAL_'))}
    env.update(PIP_NO_INDEX='1', PIP_DISABLE_PIP_VERSION_CHECK='1')

    def command(label, args):
        result = subprocess.run(args, cwd=source, env=env, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=300)
        steps.append({'check': label, 'returncode': result.returncode,
                      'stdout': result.stdout[-6000:], 'stderr': result.stderr[-3000:]})
        (output / 'acceptance.json').write_text(json.dumps(
            {'archive': proof, 'steps': steps, 'model_calls': 0,
             'fresh_dependencies_installed': False,
             'dependency_note': 'Existing tested dependencies; freshly built non-editable product/bench wheels.'},
            indent=2), encoding='utf-8')
        if result.returncode:
            raise RuntimeError(label + ' failed; inspect acceptance.json')

    command('build-noneditable-wheels', [build_python, '-m', 'pip', 'wheel', '--no-deps',
        '--no-build-isolation', '--no-index', '--wheel-dir', str(wheels),
        str(source), str(source / 'packages/tableflow-bench')])
    command('install-local-wheels', [build_python, '-m', 'pip', 'install', '--no-deps',
        '--no-index', '--target', str(site), *map(str, sorted(wheels.glob('*.whl')))])
    env['PYTHONPATH'] = str(site)
    command('import-from-installed-wheels', [sys.executable, '-c',
        'from pathlib import Path; import tableflow.extraction as p; '
        'import tableflow_bench.extraction as b; '
        f'site=Path({str(site)!r}).resolve(); '
        'assert Path(p.__file__).resolve().is_relative_to(site); '
        'assert Path(b.__file__).resolve().is_relative_to(site); '
        'print("Product and benchmark loaded from non-editable wheels")'])
    for name, args in [('doctor', ['tableflow_bench.extraction', 'doctor']),
                       ('hdrbench-help', ['tableflow_bench.extraction.hdrbench', '--help']),
                       ('bird-help', ['tableflow_bench.extraction.bird_interact.cli', '--help']),
                       ('spider-help', ['tableflow_bench.extraction.spider2_dbt.cli', '--help'])]:
        command(name, [sys.executable, '-m', *args])
    command('extracted-offline-smoke', [sys.executable, '-m', 'pytest',
        'packages/tableflow-bench/extraction/tests/test_extraction_lightweight.py', '-q'])
    print(json.dumps({'passed': True, 'checks': len(steps), 'model_calls': 0,
                      'report': str(output / 'acceptance.json')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--build-python', default=sys.executable)
    args = parser.parse_args()
    run(args.archive.resolve(), args.output.resolve(), args.build_python)
