"""Restore only local DBT source/gold databases; never run upstream destructive setup."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile


def restore(archive: Path, target: Path, ids: set[str]) -> list[str]:
    restored = []
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            parts = Path(entry.filename).parts
            if len(parts) < 2 or parts[0] not in ids or not entry.filename.endswith('.duckdb'):
                continue
            destination = (target / parts[0] / parts[-1]).resolve()
            if not destination.is_relative_to(target.resolve()):
                raise ValueError('Unsafe archive path')
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                with bundle.open(entry) as source:
                    expected = hashlib.file_digest(source, 'sha256').hexdigest()
                with destination.open('rb') as source:
                    actual = hashlib.file_digest(source, 'sha256').hexdigest()
                if actual != expected:
                    raise ValueError(f'Refusing to overwrite a different database: {destination}')
            else:
                with bundle.open(entry) as source, destination.open('xb') as output:
                    shutil.copyfileobj(source, output)
            restored.append(parts[0])
    return sorted(set(restored))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--archives', type=Path, required=True)
    parser.add_argument('--previous-manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    public = args.root / 'examples/spider2-dbt.jsonl'
    previous = [json.loads(line) for line in args.previous_manifest.read_text(encoding='utf-8').splitlines() if line.strip()]
    current = [json.loads(line) for line in public.read_text(encoding='utf-8').splitlines() if line.strip()]
    if {r['instance_id']: r['instruction'] for r in previous} != {r['instance_id']: r['instruction'] for r in current}:
        raise ValueError('Upstream public tasks differ from the previous evaluation manifest; inspect before restoring.')
    ids = {row['instance_id'] for row in previous}
    sources = restore(args.archives / 'DBT_start_db.zip', args.root / 'examples', ids)
    gold = restore(args.archives / 'dbt_gold.zip', args.root / 'evaluation_suite/gold', ids)
    report = {'model_calls': 0, 'public_tasks': len(ids), 'source_task_ids': sources,
              'source_tasks': len(sources), 'gold_tasks': len(gold),
              'tasks_without_local_source': sorted(ids - set(sources)),
              'source_tasks_missing_gold': sorted(set(sources) - set(gold)),
              'same_previous_public_instructions': True,
              'public_manifest_sha256': hashlib.sha256(public.read_bytes()).hexdigest(),
              'root': str(args.root.resolve())}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))
    if report['source_tasks_missing_gold']:
        print('WARNING: three-task gold gap is retained explicitly; do not run those tasks before restoring scoring.')


if __name__ == '__main__':
    main()
