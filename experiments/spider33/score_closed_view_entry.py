"""Score immutable closed Entry replay candidates; never regenerate or merge."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.runner import DbtRunRecord, write_submission_metadata
from extraction.spider2_dbt.score import score_submission_isolated


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    source = ROOT / 'runs/spider33_20261025/view_writeback_entry_replay_r1'
    output = ROOT / 'runs/spider33_20261025/view_writeback_entry_closed_score_single_thread_r1'
    if output.exists():
        raise ValueError('Closed replay score already exists; do not retry.')
    report = json.loads((source / 'report.json').read_text(encoding='utf-8'))
    if (report.get('model_calls') != 0 or not report.get('public_inputs_unchanged')
            or len(report.get('rows', [])) != 2):
        raise ValueError('A complete zero-HTTP paired Entry replay is required.')
    hashes, rows = {}, []
    for row in report['rows']:
        if row['stubbed_generation_replies_consumed'] != 4:
            raise ValueError('Both arms must consume the same four saved replies.')
        arm = row['arm']
        records = [DbtRunRecord(**json.loads(line)) for line in
                   (source / arm / 'records.jsonl').read_text(encoding='utf-8').splitlines()]
        if len(records) != 1 or records[0].task_id != 'f1001':
            raise ValueError('The fixed one-task replay is required.')
        record = records[0]
        if record.error_class:
            raise ValueError('Unexpected replay failure; do not manufacture a submission.')
        original = source / arm / 'submission' / record.task_id / record.answer_or_path
        hashes[arm] = digest(original)
        copied = output / arm / record.task_id / record.answer_or_path
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, copied)
        write_submission_metadata(records, output / arm)
        rows.append({'arm': arm, 'candidate_sha256': hashes[arm]})
    # Match the frozen full-cohort scorer policy. Live views with tied LIMIT
    # boundaries can change selected rows under another DuckDB thread count.
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline scorer only')):
        for row in rows:
            row['score'] = score_submission_isolated(
                spider2_dbt_root=ROOT / 'external/spider2-upstream/spider2-dbt',
                submission_dir=output / row['arm'], candidate_timeout_seconds=90)
    for row in report['rows']:
        arm = row['arm']
        records = [json.loads(line) for line in (source / arm / 'records.jsonl').read_text(encoding='utf-8').splitlines()]
        original = source / arm / 'submission' / 'f1001' / records[0]['answer_or_path']
        if digest(original) != hashes[arm]:
            raise ValueError('Closed replay input was modified by scoring.')
    result = {'kind': 'closed_actual_entry_replay_score_not_fresh_accuracy',
        'rows': rows, 'actual_model_calls': 0, 'api_cost_usd': 0,
        'source_candidates_unchanged': True, 'formal_scores_modified': False,
        'scorer_threads': 1,
        'prior_unpinned_score_report': 'view_writeback_entry_closed_score_r1/report.json',
        'missing_score_reason': 'The prior offline diagnostic omitted submission metadata export, not an agent failure.'}
    (output / 'report.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
