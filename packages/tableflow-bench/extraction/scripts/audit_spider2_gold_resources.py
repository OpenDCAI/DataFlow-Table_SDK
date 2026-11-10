"""Offline official-gold audit; optionally alias unambiguous same-task filenames."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--alias-unique-filenames', action='store_true')
    parser.add_argument('--schema-only', action='store_true', help='Cheap resource inventory; paid work still requires the task-specific official self-match gate.')
    args = parser.parse_args()
    from extraction.spider2_dbt.score import _load_matcher
    import duckdb

    root = args.root.resolve()
    gold = root / 'evaluation_suite/gold'
    matcher = _load_matcher(root)
    rows, aliases = [], []
    for line in (gold / 'spider2_eval.jsonl').read_text(encoding='utf-8').splitlines():
        meta = json.loads(line)
        task_id = meta['instance_id']
        folder = gold / task_id
        if not folder.resolve().is_relative_to(gold):
            raise ValueError('Unsafe task ID')
        evaluations = meta['evaluation']
        evaluations = evaluations if isinstance(evaluations, list) else [evaluations]
        outcomes = []
        for evaluation in evaluations:
            params = dict(evaluation['parameters'])
            expected = folder / params['gold']
            if not expected.resolve().is_relative_to(folder.resolve()):
                raise ValueError('Unsafe gold filename')
            candidate = expected
            if not expected.is_file() and args.alias_unique_filenames:
                choices = list(folder.glob('*.duckdb'))
                if len(choices) == 1:
                    candidate = choices[0]
            if not candidate.is_file():
                outcomes.append({'ready': False, 'reason': 'missing_database'})
                continue
            with duckdb.connect(str(candidate), read_only=True) as connection:
                tables = {r[0] for r in connection.execute('SELECT table_name FROM information_schema.tables').fetchall()}
            missing = sorted(set(params.get('condition_tabs') or []) - tables)
            if missing:
                outcomes.append({'ready': False, 'reason': 'missing_required_tables', 'tables': missing})
                continue
            if args.schema_only:
                if candidate != expected:
                    outcomes.append({'ready': False, 'reason': 'filename_requires_official_self_match'})
                    continue
                outcomes.append({'ready': True, 'reason': 'schema_inventory_only_not_a_paid_gate'})
                alternatives = [p for p in folder.glob('*.duckdb') if p != expected]
                if len(alternatives) == 1:
                    def digest(file):
                        with file.open('rb') as handle:
                            return hashlib.file_digest(handle, 'sha256').hexdigest()
                    original_hash = digest(alternatives[0])
                    if original_hash == digest(expected):
                        aliases.append({'task_id': task_id, 'original': alternatives[0].name,
                                        'official_filename': expected.name, 'sha256': original_hash,
                                        'policy': 'verified_byte_identical_same_task_filename_alias'})
                continue
            params['gold'] = str(candidate)
            try:
                ready = bool(matcher(str(candidate), **params))
                error = None
            except Exception as exc:
                ready, error = False, str(exc)
            if ready and candidate != expected:
                with candidate.open('rb') as handle:
                    digest = hashlib.file_digest(handle, 'sha256').hexdigest()
                shutil.copyfile(candidate, expected)
                aliases.append({'task_id': task_id, 'original': candidate.name, 'official_filename': expected.name,
                                'sha256': digest, 'policy': 'same_task_unique_database_and_official_self_match'})
            outcomes.append({'ready': ready, 'reason': 'official_self_match' if ready else 'self_match_failed', 'error': error})
        rows.append({'task_id': task_id, 'ready': any(row['ready'] for row in outcomes), 'evaluations': outcomes})
    report = {'model_calls': 0, 'readiness_level': 'schema_only' if args.schema_only else 'official_self_match',
              'tasks': rows, 'ready': sum(row['ready'] for row in rows),
              'not_ready': sum(not row['ready'] for row in rows), 'filename_aliases': aliases}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'tasks'}))


if __name__ == '__main__':
    main()
