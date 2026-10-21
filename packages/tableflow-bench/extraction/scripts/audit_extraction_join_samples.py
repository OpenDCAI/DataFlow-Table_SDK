"""Compare bounded public join evidence at two sample sizes; HTTP is forbidden."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from tableflow.extraction.core.native_engine import load_native_tables
from tableflow.extraction.core.evidence_quality import sample_key_profile
from tableflow.extraction.tools import core_tools
from tableflow_bench.extraction.hdrbench import load_case, build_datasource_specs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bench-root', type=Path, required=True)
    parser.add_argument('--tasks-file', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    tasks = json.loads(args.tasks_file.read_text(encoding='utf-8'))
    records = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP during evidence audit')):
        for task in tasks:
            case_id, level = task.split('/')
            case = load_case(args.bench_root / case_id / 'variants/A', level)
            frames = dict(enumerate(load_native_tables(build_datasource_specs(case)).items()))
            row = {'task': task, 'source_rows': {name: len(frame) for name, frame in frames.values()}}
            for limit in (20, 128):
                with patch.object(core_tools, 'sample_key_profile', side_effect=lambda series, _limit: sample_key_profile(series, limit)):
                    candidates = core_tools._cross_datasource_join_candidates(frames, sample_values=2)
                unique = {}
                for values in candidates.values():
                    for item in values:
                        key = (item['left'], item['left_column'], item['right'], item['right_column'])
                        unique[key] = {key: value for key, value in item.items() if key in {
                            'left', 'left_column', 'right', 'right_column', 'confidence', 'coverage', 'requires_normalization'}}
                row[str(limit)] = list(unique.values())
            records.append(row)
    report = {'model_calls': 0, 'records': records,
              'scope': 'Public data only. No expected answers or hidden transformation metadata are used.'}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({'model_calls': 0, 'tasks': len(records),
                      'changed_candidate_sets': sum(row['20'] != row['128'] for row in records)}, indent=2))


if __name__ == '__main__':
    main()
