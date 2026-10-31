"""Preserve/score an interrupted existing candidate, not a fresh valid run."""

import argparse
import json
import os
from pathlib import Path
import shutil

import prepare_worklist_validation as prep
from extraction.spider2_dbt.score import score_submission_isolated

ROOT = prep.ROOT
TRIAL = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r1/paid_controller/provider001__enhanced/trial'
WORKSPACE = Path(os.environ['TEMP']) / 'tableflow-spider2-dbt-_7extwpd/project'
OUTPUT = ROOT / 'runs/spider33_20261027/provider_interrupted_candidate_probe_r1'


def main():
    if OUTPUT.exists() or (TRIAL / 'summary.json').exists():
        raise ValueError('Only this unscored interrupted attempt, with a fresh probe output.')
    database = WORKSPACE / 'provider.duckdb'
    if not database.is_file() or database.stat().st_size > 512 * 1024 ** 2:
        raise ValueError('Missing or oversized saved candidate.')
    starts = [json.loads(line) for path in (TRIAL / 'attempt-starts').glob('*.jsonl')
              for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    ends = [json.loads(line) for path in (TRIAL / 'usage-ledger').glob('*.jsonl')
            for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    if (not 0 < len(starts) <= 20 or len(starts) != len(ends)
            or {r['attempt_id'] for r in starts} != {r['attempt_id'] for r in ends}
            or any(not r.get('usage_known') or r.get('http_status') != 200 for r in ends)):
        raise ValueError('The original request budget/accounting is not complete.')
    files = sorted((TRIAL / 'module-artifacts/sql').rglob('*.sql'))
    if not files:
        raise ValueError('No model-produced SQL evidence.')
    evidence = {}
    for file in files:
        relative = file.relative_to(TRIAL / 'module-artifacts/sql')
        actual = WORKSPACE / relative
        if not actual.is_file() or prep.digest(actual) != prep.digest(file):
            raise ValueError('Saved SQL differs from the original module receipt: ' + str(relative))
        evidence[relative.as_posix()] = prep.digest(file)
    snapshot = {'task_id': 'provider001', 'model_calls': 0, 'fresh_valid_run': False,
        'scope': 'Posthoc existing-candidate diagnostic only. Do not replace the interrupted main outcome.',
        'original_requests': len(starts), 'original_terminal_receipts': len(ends),
        'source_workspace': str(WORKSPACE), 'candidate_before_sha256': prep.digest(database),
        'generated_sql_sha256': evidence, 'sql_rewritten': False, 'dbt_build_executed': False}
    prep.write(OUTPUT / 'probe_manifest.json', snapshot)
    for file in files:
        relative = file.relative_to(TRIAL / 'module-artifacts/sql')
        destination = OUTPUT / 'generated_sql' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file, destination)
    target = OUTPUT / 'submission/provider001/provider.duckdb'
    target.parent.mkdir(parents=True)
    shutil.copy2(database, target)
    if prep.digest(database) != snapshot['candidate_before_sha256'] or prep.digest(target) != snapshot['candidate_before_sha256']:
        raise ValueError('Candidate changed during preservation.')
    metadata = {'instance_id': 'provider001', 'answer_or_path': 'provider.duckdb', 'answer_type': 'file'}
    (OUTPUT / 'submission/results_metadata.jsonl').write_text(json.dumps(metadata) + '\n', encoding='utf-8')
    score_preserved()


def score_preserved():
    if (OUTPUT / 'score.json').exists() or (OUTPUT / 'closure.json').exists():
        raise ValueError('This offline probe was already scored.')
    snapshot = prep.read(OUTPUT / 'probe_manifest.json')
    database = WORKSPACE / 'provider.duckdb'
    target = OUTPUT / 'submission/provider001/provider.duckdb'
    if prep.digest(target) != snapshot['candidate_before_sha256']:
        raise ValueError('Preserved candidate changed.')
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    score = score_submission_isolated(spider2_dbt_root=ROOT / 'external/spider2-upstream/spider2-dbt',
                                     submission_dir=OUTPUT / 'submission', candidate_timeout_seconds=90)
    prep.write(OUTPUT / 'score.json', score)
    prep.write(OUTPUT / 'closure.json', {'model_calls': 0, 'api_cost_usd': 0,
        'candidate_unchanged': prep.digest(database) == snapshot['candidate_before_sha256'],
        'main_record_changed': False, 'official_probe_score': score})
    print(json.dumps({'posthoc_probe_only': True, 'model_calls': 0, 'score': score}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--score-preserved', action='store_true')
    args = parser.parse_args()
    score_preserved() if args.score_preserved else main()
