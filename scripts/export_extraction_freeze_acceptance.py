"""Publish allowlisted local acceptance facts, not installation logs or secrets."""

import argparse
import json
from pathlib import Path
import re
import zipfile

from freeze_extraction import verify


def export(archive, acceptance, log, output):
    if output.exists():
        raise ValueError('Fresh evidence output required')
    identity = verify(archive)
    raw = json.loads(acceptance.read_text(encoding='utf-8'))
    if raw['archive']['archive_sha256'] != identity['archive_sha256']:
        raise ValueError('Acceptance belongs to a different archive')
    steps = raw['steps']
    expected = ['build-noneditable-wheels', 'install-local-wheels', 'import-from-installed-wheels',
                'doctor', 'hdrbench-help', 'bird-help', 'spider-help', 'extracted-offline-smoke']
    if [step['check'] for step in steps] != expected or any(step['returncode'] for step in steps):
        raise ValueError('Expected eight successful acceptance checks')
    text = log.read_text(encoding='utf-8-sig')
    counts = re.search(r'(\d+) passed, (\d+) skipped, (\d+) subtests passed', text)
    if not counts or re.search(r'\b[1-9]\d* (?:failed|errors?)\b', text):
        raise ValueError('Expected complete successful offline regression log')
    with zipfile.ZipFile(archive) as bundle:
        inventory = json.loads(bundle.read('FREEZE_MANIFEST.json'))
    smoke = re.search(r'(\d+) passed', steps[-1]['stdout'])
    if not smoke:
        raise ValueError('Smoke result is missing')
    summary = {'kind': 'offline_freeze_acceptance', 'model_calls': 0,
        'archive': identity, 'archive_bytes': archive.stat().st_size,
        'checks': [{'name': item['check'], 'returncode': item['returncode']} for item in steps],
        'frozen_package_tests': dict(zip(('passed', 'skipped', 'subtests_passed'), map(int, counts.groups()))),
        'smoke_passed': int(smoke.group(1)),
        'skip_reasons': ['Windows symlink creation capability unavailable',
                         'Optional isolated dbt environment not bundled',
                         'Optional original public project not bundled',
                         'Optional original public input not bundled'],
        'limitations': ['Third-party dependencies reused from tested environment; not a new online lock install.',
                        'Full BIRD/Spider services and model access were not tested by this acceptance.',
                        'Historical candidate tests require archived Git objects.',
                        'No raw build logs, prompts, response bodies or environment variables exported.']}
    output.mkdir(parents=True)
    for name, body in [('freeze_inventory_v4.json', inventory), ('acceptance_summary.json', summary)]:
        (output / name).write_text(json.dumps(body, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'exported_files': 2, 'model_calls': 0, 'tests': summary['frozen_package_tests']}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--acceptance', type=Path, required=True)
    parser.add_argument('--test-log', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    export(args.archive, args.acceptance, args.test_log, args.output)
