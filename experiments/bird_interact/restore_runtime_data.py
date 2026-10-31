"""Restore public metadata without changing the frozen task input."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

import requests


ROOT = Path(__file__).resolve().parents[2]
REVISION = '7435794ee1688d1915a83bbda6eaa2f8c729f563'


def main():
    target = ROOT / 'external/BIRD-Interact/BIRD-Interact-ADK/bird-interact-lite'
    target.mkdir(parents=True, exist_ok=True)
    files = []
    tree = subprocess.check_output(['git', '-C', str(ROOT / 'external/bird-interact-lite'),
                                    'ls-tree', '-r', REVISION], text=True)
    session = requests.Session()
    session.proxies.update(http='http://127.0.0.1:7897', https='http://127.0.0.1:7897')
    for line in tree.splitlines():
        fields, name = line.split('\t', 1)
        if not name.endswith(('_schema.txt', '_kb.jsonl', '_column_meaning_base.json')):
            continue
        path = (target / name).resolve()
        if not path.is_relative_to(target.resolve()):
            raise ValueError('Unsafe metadata path')
        expected = fields.split()[2]
        content = path.read_bytes() if path.exists() else None
        if content is None or hashlib.sha1(b'blob ' + str(len(content)).encode() + b'\0' + content).hexdigest() != expected:
            response = session.get(f'https://huggingface.co/datasets/birdsql/bird-interact-lite/resolve/{REVISION}/{name}', timeout=(15, 60))
            response.raise_for_status()
            content = response.content
            if hashlib.sha1(b'blob ' + str(len(content)).encode() + b'\0' + content).hexdigest() != expected:
                raise ValueError('Metadata does not match pinned git blob: ' + name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        files.append({'path': name, 'sha256': hashlib.sha256(content).hexdigest()})
        print(name, flush=True)
    scoring = ROOT / 'runs/bird_interact_20261027/restored_scoring_historical_exact_r2/bird_interact_with_gt.jsonl'
    shutil.copyfile(scoring, target / 'bird_interact_data.jsonl')
    evidence = {'metadata_revision': REVISION, 'files': files, 'schema_count': len(list(target.glob('*/*_schema.txt'))),
                'scoring_sha256': hashlib.sha256(scoring.read_bytes()).hexdigest()}
    (target / 'restoration.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
    print(json.dumps({'metadata_files': len(files), 'schema_count': evidence['schema_count']}))


if __name__ == '__main__':
    main()
