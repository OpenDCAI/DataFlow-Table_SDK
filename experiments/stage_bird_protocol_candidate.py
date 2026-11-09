"""Stage a small isolated product patch, never modify an admitted formal source."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
MODULE = Path('tableflow/extraction/agents/interactive_sql_agent.py')
BASE_SHA = '24c67baef9b221dcee63e06225918d6f7361d3623c55064a6ba9d87de0078f02'
CANDIDATE_SHA = '8fcafb54939d1337aacd45b708da1302fbca37152ec25cdd77ca7e3bb24b29c0'
WIDE_SHA = '0e08736a02c0118a7107ee5c36ca00225dbe444ad9531daaf1474145d67d8f65'


def normalized_digest(path):
    return hashlib.sha256(path.read_text(encoding='utf-8').encode()).hexdigest()


def apply_reviewed_patch(destination, patch):
    # Ignore any enclosing checkout: git apply otherwise silently skips hunks
    # when the review bundle is unpacked beneath another repository.
    env = dict(os.environ)
    env.pop('GIT_DIR', None)
    env.pop('GIT_WORK_TREE', None)
    env['GIT_CEILING_DIRECTORIES'] = str(destination.resolve().parent)
    subprocess.run(['git', 'apply', '--unidiff-zero', '--ignore-space-change', str(patch)],
                   cwd=destination, env=env, capture_output=True, check=True)


def stage(source, destination, *, plan_output_limit=500):
    if plan_output_limit not in (500, 4000):
        raise ValueError('Only the two declared diagnostic variants are supported.')
    if destination.exists() or normalized_digest(source / MODULE) != BASE_SHA:
        raise ValueError('An untouched frozen base and a fresh destination are required.')
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    apply_reviewed_patch(destination, ROOT / 'experiments/bird_repair_protocol_candidate.patch')
    if normalized_digest(destination / MODULE) != CANDIDATE_SHA:
        raise ValueError('The staged candidate differs from the reviewed patch.')
    if plan_output_limit == 4000:
        apply_reviewed_patch(destination, ROOT / 'experiments/bird_repair_protocol_wide.patch')
        if normalized_digest(destination / MODULE) != WIDE_SHA:
            raise ValueError('The staged wide-plan variant differs from its declared patch.')
    for original in source.rglob('*.py'):
        relative = original.relative_to(source)
        if relative != MODULE and original.read_bytes() != (destination / relative).read_bytes():
            raise ValueError('Unrelated product code changed: ' + str(relative))
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--destination', required=True, type=Path)
    args = parser.parse_args()
    print(stage(args.source.resolve(), args.destination.resolve()))
